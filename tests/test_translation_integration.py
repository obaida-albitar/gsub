"""End-to-end GTK integration tests for subtitle translation in GsubWindow.

Uses a real GsubWindow (with StubPlayer replacing libmpv) under Xvfb and mocks
only the provider HTTP layer (``provider.translate_batch``) so the full
TranslationService -> TranslationPanel / BatchTranslateDialog -> GsubWindow ->
CommandManager -> EditorPanel / SubtitleListView / BatchFileList stack runs
deterministically without network traffic.
"""

from __future__ import annotations

import threading
import time

import pytest

from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
from gsub.preferences import AppPreferences, load_preferences
from gsub.resources import register_resources
from gsub.translation.models import (
    CueStatus,
    TranslationCancelledError,
    TranslationError,
    TranslationSettings,
)
from gsub.translation.providers import get_provider
from gsub.translation.secrets import PROVIDER_ENV_VARS, SecretStore
from gsub.translation.service import TranslationService

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk

    register_resources()
    try:
        Gtk.init()
        Adw.init()
    except Exception:
        pass
    _HAS_DISPLAY = Gdk.Display.get_default() is not None
except Exception:  # pragma: no cover - headless environment without GTK
    _HAS_DISPLAY = False

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _HAS_DISPLAY, reason="no display available for GTK tests"),
]

from gsub.window import GsubWindow  # noqa: E402
from tests.test_window import StubPlayer  # noqa: E402

SRT_SAMPLE = """1
00:00:01,000 --> 00:00:03,000
Hello world

2
00:00:04,000 --> 00:00:06,000
How are you?

3
00:00:07,000 --> 00:00:09,000
Good morning
"""

SRT_EXTERNAL_REF = """1
00:00:01,000 --> 00:00:03,000
Reference line one

2
00:00:04,000 --> 00:00:06,000
Reference line two

3
00:00:07,000 --> 00:00:09,000
Reference line three
"""

ASS_SAMPLE = """[Script Info]
Title: Translation Test
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100.0,100.0,0.0,0.0,1,2.0,0.0,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\i1}Hello {\\b1}world{\\b0}{\\i0}
Dialogue: 0,0:00:04.00,0:00:06.00,Default,,0,0,0,,How are you?
Dialogue: 0,0:00:07.00,0:00:09.00,Default,,0,0,0,,Good morning
"""


def _pump(iterations: int = 12) -> None:
    ctx = GLib.MainContext.default()
    for _ in range(iterations):
        ctx.iteration(False)


def _wait_until(predicate, timeout: float = 5.0) -> None:
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while ctx.pending():
            ctx.iteration(False)
        if predicate():
            for _ in range(5):
                ctx.iteration(False)
            return
        time.sleep(0.01)
    while ctx.pending():
        ctx.iteration(False)
    assert predicate(), "Timed out waiting for GTK async condition"


def _collect_menu_actions(menu: Gio.MenuModel) -> dict[str, str]:
    """Recursively return {action_name: label} for all items in a Gio.MenuModel."""
    found: dict[str, str] = {}
    for i in range(menu.get_n_items()):
        act_v = menu.get_item_attribute_value(i, Gio.MENU_ATTRIBUTE_ACTION, None)
        lbl_v = menu.get_item_attribute_value(i, Gio.MENU_ATTRIBUTE_LABEL, None)
        if act_v is not None:
            found[act_v.get_string()] = lbl_v.get_string() if lbl_v is not None else ""
        for link in (Gio.MENU_LINK_SECTION, Gio.MENU_LINK_SUBMENU):
            sub = menu.get_item_link(i, link)
            if sub is not None:
                found.update(_collect_menu_actions(sub))
    return found


@pytest.fixture(scope="module")
def app_window(tmp_path_factory):
    config_dir = tmp_path_factory.mktemp("translation-integration-config")
    orig_get_config_dir = GsubWindow._get_config_dir
    GsubWindow._get_config_dir = lambda _self: str(config_dir)
    app = Adw.Application(
        application_id="io.github.obaidaalbitar.gsub.translation-integration-tests"
    )
    app.register(None)
    win = GsubWindow(application=app)
    win.errors = []
    win.toasts = []
    win._show_error = win.errors.append
    win._show_toast = win.toasts.append
    try:
        yield win, config_dir
    finally:
        win._stop_recovery_timer()
        win.destroy()
        GsubWindow._get_config_dir = orig_get_config_dir


@pytest.fixture
def window(app_window, tmp_path, monkeypatch):
    win, config_dir = app_window

    for env_var in PROVIDER_ENV_VARS.values():
        monkeypatch.delenv(env_var, raising=False)

    # Dismiss any leftover dialogs from previous tests.
    for attr in ("_preferences_dialog", "_batch_translate_dialog"):
        dlg = getattr(win, attr, None)
        if dlg is not None:
            dlg.force_close()
            setattr(win, attr, None)

    win.editor_panel.flush_pending_changes()
    win._close_document_dialogs()
    if win.document is not None:
        win.document.modified = False
    for item in win.batch_file_list.get_all_files():
        item.modified = item.document.modified = False
    win.batch_file_list.clear()
    win.command_manager.clear()
    win.batch_command_manager.clear()
    win.document = None
    win.current_file = None
    win.current_video_file = None
    win.video_player = StubPlayer()

    # Fresh isolated SecretStore (no keyring) and default preferences per test.
    secret_dir = tmp_path / "secrets"
    secret_dir.mkdir()
    win._secret_store = SecretStore(config_dir=str(secret_dir), enable_keyring=False)
    win._translation_service = TranslationService(secret_store=win._secret_store)
    win._apply_preferences(AppPreferences(), sync_player_prefs=False)
    win._save_config({})
    win._navigate_to_home()
    win.errors.clear()
    win.toasts.clear()
    _pump()
    return win


def _open_temp_file(win, tmp_path, filename: str, content: str):
    path = tmp_path / filename
    path.write_text(content, encoding="utf-8")
    assert win._open_file_now(Gio.File.new_for_path(str(path)))
    _pump()
    assert not win.errors
    return path


def _activate(win, action_name: str) -> None:
    action = win.lookup_action(action_name)
    assert action is not None, f"Missing action {action_name}"
    assert action.get_enabled(), f"Action {action_name} is disabled"
    action.activate(None)
    _pump()


class TestTranslationActionsAndMenus:
    def test_actions_shortcut_menus_and_gating(self, window, tmp_path):
        app = window.get_application()
        assert "<Control><Alt>t" in app.get_accels_for_action("win.translate")
        assert "<Control><Alt>r" in app.get_accels_for_action("win.toggle-reference")
        toggle_action = window.lookup_action("toggle-reference")
        assert toggle_action.get_state() is not None
        assert toggle_action.get_state().get_boolean() is False

        # Header translate button uses the custom symbolic icon (no locale flag).
        assert window.translate_button.get_icon_name() == "gsub-translate-symbolic"

        # Home view with no document: all translation actions disabled.
        for name in (
            "translate",
            "translate-selected",
            "export-translated",
            "load-reference-subtitle",
            "toggle-reference",
            "clear-reference",
        ):
            action = window.lookup_action(name)
            assert action is not None, name
            assert action.get_enabled() is False, name

        # Open a document -> Editor view enables translate/export/load-ref,
        # while toggle/clear-reference stay disabled until a session is active.
        _open_temp_file(window, tmp_path, "sample.srt", SRT_SAMPLE)
        assert window.lookup_action("translate").get_enabled() is True
        assert window.lookup_action("export-translated").get_enabled() is True
        assert window.lookup_action("load-reference-subtitle").get_enabled() is True
        assert window.lookup_action("toggle-reference").get_enabled() is False
        assert window.lookup_action("clear-reference").get_enabled() is False

        # translate-selected follows SubtitleListView selection state.
        window.subtitle_list.select_entry(-1)
        _pump()
        assert window.lookup_action("translate-selected").get_enabled() is False
        window.subtitle_list.select_entry(0)
        _pump()
        assert window.lookup_action("translate-selected").get_enabled() is True

        # Subtitle Tools menu, Editor primary menu & SubtitleListView context menu expose entries.
        tools_actions = _collect_menu_actions(window.tools_button.get_menu_model())
        assert "win.translate" in tools_actions
        assert "win.load-reference-subtitle" in tools_actions
        assert "win.toggle-reference" in tools_actions
        assert "win.clear-reference" in tools_actions

        editor_actions = _collect_menu_actions(window.menu_button.get_menu_model())
        assert "win.translate" in editor_actions
        assert "win.toggle-reference" in editor_actions
        assert "win.export-translated" in editor_actions

        context_actions = _collect_menu_actions(window.subtitle_list.context_menu)
        assert "win.translate-selected" in context_actions
        assert context_actions["win.translate-selected"] == "Translate Selected…"

        # Switching to Batch view disables editor-only translation actions.
        window._navigate_to_batch()
        for name in (
            "translate",
            "translate-selected",
            "export-translated",
            "load-reference-subtitle",
            "toggle-reference",
            "clear-reference",
        ):
            assert window.lookup_action(name).get_enabled() is False, name

        window._navigate_to_editor()
        assert window.lookup_action("translate").get_enabled() is True


class TestEditorTranslationWorkflow:
    def test_open_and_close_panel_untouched_keeps_reference_card_hidden_and_cleans_session(
        self, window, tmp_path
    ):
        _open_temp_file(window, tmp_path, "episode.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        assert window.review_stack.get_visible_child_name() == "subtitles"
        assert window.editor_panel.reference_card.get_visible() is False

        _activate(window, "translate")

        assert window.review_stack.get_visible_child_name() == "translation"
        panel = window._translation_panel
        assert panel is not None
        assert panel.get_parent() is window.translation_container
        # Originals are safely snapshotted, but untouched docs do NOT pop up a duplicate card
        # and keep both toggle-reference and clear-reference disabled.
        assert window._translation_session.is_active is True
        assert window._has_meaningful_reference() is False
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False
        assert window.lookup_action("clear-reference").get_enabled() is False
        assert panel.clear_reference_button.get_sensitive() is False
        assert panel.toggle_reference_button.get_sensitive() is False
        assert panel.toggle_reference_button.get_active() is False

        # Closing TranslationPanel while untouched drops the session and leaves no card.
        panel.close()
        _pump()
        assert window.review_stack.get_visible_child_name() == "subtitles"
        assert window._translation_session.is_active is False
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("clear-reference").get_enabled() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False

        # Re-activating win.translate reuses the same panel instance and stays clean.
        _activate(window, "translate")
        assert window._translation_panel is panel
        assert window.review_stack.get_visible_child_name() == "translation"
        assert window._translation_session.is_active is True
        assert window.editor_panel.reference_card.get_visible() is False

    def test_smart_reference_lifecycle_dismiss_toggle_and_reshow(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "episode.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        _activate(window, "translate")
        panel = window._translation_panel
        assert window.editor_panel.reference_card.get_visible() is False

        provider = get_provider("google_free")
        monkeypatch.setattr(
            provider,
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[ES] {c.text}" for c in cues
            },
        )

        # Translating cue #0 immediately reveals the Original Reference card.
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)

        assert window.document.entries[0].text == "[ES] Hello world"
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.reference_title.get_text() == "Original Reference"
        assert window.editor_panel.get_reference_text() == "Hello world"
        assert window.editor_panel.reference_status_pill.get_text() == "Translated"
        toggle_action = window.lookup_action("toggle-reference")
        assert toggle_action.get_enabled() is True
        assert toggle_action.get_state().get_boolean() is True
        assert panel.toggle_reference_button.get_sensitive() is True
        assert panel.toggle_reference_button.get_active() is True
        assert window.lookup_action("clear-reference").get_enabled() is True
        assert panel.clear_reference_button.get_sensitive() is True

        # Clicking inline close button while TranslationPanel is open hides the card,
        # and TranslationPanel's header toggle button immediately restores it.
        window.editor_panel.ref_close_btn.emit("clicked")
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False
        assert toggle_action.get_enabled() is True
        assert toggle_action.get_state().get_boolean() is False
        assert panel.toggle_reference_button.get_sensitive() is True
        assert panel.toggle_reference_button.get_active() is False

        panel.toggle_reference_button.emit("clicked")
        _pump()
        assert window.editor_panel.reference_card.get_visible() is True
        assert toggle_action.get_state().get_boolean() is True
        assert panel.toggle_reference_button.get_active() is True

        # Closing TranslationPanel AFTER translating keeps session & card visible for proofreading.
        panel.close()
        _pump()
        assert window.review_stack.get_visible_child_name() == "subtitles"
        assert window._translation_session.is_active is True
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.get_reference_text() == "Hello world"

        # Smart per-cue visibility: selecting untouched cue #1 hides the card and
        # disables toggle-reference (no duplicate text!), while clear-reference stays enabled.
        window.subtitle_list.select_entry(1)
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False
        assert toggle_action.get_enabled() is False
        assert toggle_action.get_state().get_boolean() is False
        assert window.lookup_action("clear-reference").get_enabled() is True

        # Multi-selection and empty selection also hide the card and disable toggle-reference.
        window.subtitle_list.select_entry(0, clear_others=True)
        _pump()
        assert window.editor_panel.reference_card.get_visible() is True
        assert toggle_action.get_enabled() is True
        assert toggle_action.get_state().get_boolean() is True

        window.subtitle_list.select_entry(1, clear_others=False)
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False
        assert toggle_action.get_enabled() is False
        assert toggle_action.get_state().get_boolean() is False

        window.subtitle_list.select_entry(-1)
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False
        assert toggle_action.get_enabled() is False

        # Re-selecting translated cue #0 restores the card cleanly.
        window.subtitle_list.select_entry(0)
        _pump()
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.get_reference_text() == "Hello world"
        assert toggle_action.get_enabled() is True
        assert toggle_action.get_state().get_boolean() is True

        # Clicking inline close button immediately hides the card while preserving session originals.
        window.editor_panel.ref_close_btn.emit("clicked")
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False
        assert window._translation_session.is_active is True
        assert (
            window._translation_session.get_original_text(window.document.entries[0], 0)
            == "Hello world"
        )
        assert toggle_action.get_enabled() is True
        assert toggle_action.get_state().get_boolean() is False

        # Navigating away and back to cue #0 respects the dismissal.
        window.subtitle_list.select_entry(1)
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False
        window.subtitle_list.select_entry(0)
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False
        assert toggle_action.get_enabled() is True
        assert toggle_action.get_state().get_boolean() is False

        # win.toggle-reference brings the Original Reference card right back (and toggles off again).
        _activate(window, "toggle-reference")
        assert window.editor_panel.reference_card.get_visible() is True
        assert toggle_action.get_state().get_boolean() is True
        assert window.editor_panel.get_reference_text() == "Hello world"
        assert window.editor_panel.reference_status_pill.get_text() == "Translated"

        _activate(window, "toggle-reference")
        assert window.editor_panel.reference_card.get_visible() is False
        assert toggle_action.get_state().get_boolean() is False

        # Translating another cue automatically re-shows the Original Reference card.
        window.subtitle_list.select_entry(1)
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False
        assert panel.translate_single_cue(1) is True
        _wait_until(lambda: not panel.is_running)

        assert window.document.entries[1].text == "[ES] How are you?"
        assert window.editor_panel.reference_card.get_visible() is True
        assert toggle_action.get_enabled() is True
        assert toggle_action.get_state().get_boolean() is True
        assert window.editor_panel.get_reference_text() == "How are you?"
        assert window.editor_panel.reference_status_pill.get_text() == "Translated"

    def test_failed_translation_auto_shows_reference_card(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "fail.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        _activate(window, "translate")
        panel = window._translation_panel
        assert window.editor_panel.reference_card.get_visible() is False

        def failing_translate(cues, settings, api_key, cancel_event=None):
            raise TranslationError("HTTP 429: Rate limit exceeded")

        monkeypatch.setattr(
            get_provider("google_free"), "translate_batch", failing_translate
        )

        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)

        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.FAILED
        )
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.reference_status_pill.get_text() == "Failed"
        assert window.lookup_action("toggle-reference").get_enabled() is True

        # Closing TranslationPanel preserves the failed reference for troubleshooting.
        panel.close()
        _pump()
        assert window._translation_session.is_active is True
        assert window.editor_panel.reference_card.get_visible() is True

    def test_undo_all_hides_reference_and_redo_reshows_unless_dismissed(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "undo_ref.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        _activate(window, "translate")
        panel = window._translation_panel
        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[ES] {c.text}" for c in cues
            },
        )

        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)

        panel.close()
        _pump()
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.lookup_action("toggle-reference").get_enabled() is True

        # Undoing the only translated cue hides reference_card and disables toggle-reference.
        _activate(window, "undo")
        assert window.document.entries[0].text == "Hello world"
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False

        # Redoing restores the translation and re-shows reference_card.
        _activate(window, "redo")
        assert window.document.entries[0].text == "[ES] Hello world"
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.lookup_action("toggle-reference").get_enabled() is True

        # If the user dismissed the card with × before Undo, Redo respects the dismissal.
        window.editor_panel.ref_close_btn.emit("clicked")
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False

        _activate(window, "undo")
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False

        _activate(window, "redo")
        assert window.document.entries[0].text == "[ES] Hello world"
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is True

    def test_revert_single_cue_changed_and_identical_text_hides_reference(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "revert_ref.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        _activate(window, "translate")
        panel = window._translation_panel
        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[FR] {c.text}" for c in cues
            },
        )

        # Case 1: Changed-text translation -> revert hides card & disables toggle-reference.
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)
        panel.close()
        _pump()
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.lookup_action("toggle-reference").get_enabled() is True

        window.editor_panel.ref_revert_btn.emit("clicked")
        _pump()
        assert window.document.entries[0].text == "Hello world"
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False

        # Undoing the revert brings the translated text and card back.
        _activate(window, "undo")
        assert window.document.entries[0].text == "[FR] Hello world"
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.lookup_action("toggle-reference").get_enabled() is True

        # Clean up via undo so document is back to original.
        _activate(window, "undo")
        assert window.editor_panel.reference_card.get_visible() is False

        # Case 2: Identical-text translation -> revert hides card & updates toggle-reference.
        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: c.text for c in cues
            },
        )
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.TRANSLATED
        )
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.ref_revert_btn.get_sensitive() is True
        assert window.lookup_action("toggle-reference").get_enabled() is True

        # Clicking EditorPanel's actual Revert button clears identical-text Translated status.
        window.editor_panel.ref_revert_btn.emit("clicked")
        _pump()
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.UNTRANSLATED
        )
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False

    def test_manual_edit_back_to_original_hides_reference_when_only_changed_cue(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "manual_back.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        _activate(window, "translate")
        panel = window._translation_panel
        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[ES] {c.text}" for c in cues
            },
        )

        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)
        panel.close()
        _pump()
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.lookup_action("toggle-reference").get_enabled() is True

        # Manually editing the sole translated cue back to its original hides reference_card.
        window._on_text_changed(window.editor_panel, 0, "Hello world")
        _pump()
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.UNTRANSLATED
        )
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False

    def test_ass_translate_rtl_encoding_undo_redo_manual_edit_and_revert(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "anime.ass", ASS_SAMPLE)
        assert window.document.format == SubtitleFormat.ASS
        assert window.document.styles[0].encoding == 1
        window.subtitle_list.select_entry(0)
        _pump()

        _activate(window, "translate")
        panel = window._translation_panel

        # Target Arabic (RTL) using google_free (no API key needed) with mocked HTTP layer.
        updated_settings = TranslationSettings(
            provider="google_free",
            source_language="en",
            target_language="ar",
            apply_rtl_polish=True,
        )
        panel.set_settings(updated_settings)
        window._on_translation_settings_changed(updated_settings)

        arabic_map = {
            0: "مرحبا <t0/>بالعالم",
            1: "كيف حالك؟",
            2: "صباح الخير",
        }
        provider = get_provider("google_free")
        monkeypatch.setattr(
            provider,
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: arabic_map[c.index] for c in cues
            },
        )

        window.toasts.clear()
        window.video_player.calls.clear()
        assert panel.start_translation() is True
        _wait_until(lambda: not panel.is_running)

        # 1. All cues updated (ASS override tags restored!) + style Encoding=-1.
        assert window.document.entries[0].text == r"{\i1}مرحبا {\b1}بالعالم{\b0}{\i0}"
        assert window.document.entries[1].text == "كيف حالك؟"
        assert window.document.entries[2].text == "صباح الخير"
        assert window.document.styles[0].encoding == -1
        assert window.document.modified is True
        assert any(call[0] == "queue_subtitle_redraw" for call in window.video_player.calls)
        assert any("Translated 3 subtitles" in t and "Encoding = -1" in t for t in window.toasts)

        # 2. EditorPanel reference card reflects Translated status & allows revert.
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.reference_status_pill.get_visible() is True
        assert window.editor_panel.reference_status_pill.get_text() == "Translated"
        assert window.editor_panel.reference_status_pill.has_css_class("translated")
        assert window.editor_panel.ref_revert_btn.get_sensitive() is True
        assert window.editor_panel.get_reference_text() == r"{\i1}Hello {\b1}world{\b0}{\i0}"

        # 3. Single Ctrl+Z undo restores ALL cues AND ASS style Encoding=1!
        _activate(window, "undo")
        assert window.document.entries[0].text == r"{\i1}Hello {\b1}world{\b0}{\i0}"
        assert window.document.entries[1].text == "How are you?"
        assert window.document.entries[2].text == "Good morning"
        assert window.document.styles[0].encoding == 1
        assert window.editor_panel.reference_status_pill.get_visible() is False
        assert window.editor_panel.ref_revert_btn.get_sensitive() is False

        # 4. Single Ctrl+Shift+Z redo re-applies ALL cues AND ASS style Encoding=-1!
        _activate(window, "redo")
        assert window.document.entries[0].text == r"{\i1}مرحبا {\b1}بالعالم{\b0}{\i0}"
        assert window.document.entries[1].text == "كيف حالك؟"
        assert window.document.entries[2].text == "صباح الخير"
        assert window.document.styles[0].encoding == -1
        assert window.editor_panel.reference_status_pill.get_visible() is True
        assert window.editor_panel.reference_status_pill.get_text() == "Translated"
        assert window.editor_panel.reference_status_pill.has_css_class("translated")

        # 5. Manual edit flips status pill from Translated -> Edited.
        window._on_text_changed(window.editor_panel, 0, r"{\i1}أهلا بالعالم{\i0}")
        _pump()
        assert window.document.entries[0].text == r"{\i1}أهلا بالعالم{\i0}"
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.EDITED
        )
        assert window.editor_panel.reference_status_pill.get_text() == "Edited"
        assert window.editor_panel.reference_status_pill.has_css_class("edited")

        # 6. Revert via EditorPanel reference card button restores original (undoable).
        window.editor_panel.ref_revert_btn.emit("clicked")
        _pump()
        assert window.document.entries[0].text == r"{\i1}Hello {\b1}world{\b0}{\i0}"
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.UNTRANSLATED
        )
        assert window.editor_panel.reference_status_pill.get_visible() is False
        assert window.editor_panel.ref_revert_btn.get_sensitive() is False

        # Undoing the revert restores the manually edited text and Edited status.
        _activate(window, "undo")
        assert window.document.entries[0].text == r"{\i1}أهلا بالعالم{\i0}"
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.EDITED
        )
        assert window.editor_panel.reference_status_pill.get_text() == "Edited"

    def test_editor_reference_card_translate_single_cue_button(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "single.srt", SRT_SAMPLE)
        ref_path = tmp_path / "source_ref.srt"
        ref_path.write_text(SRT_SAMPLE, encoding="utf-8")
        assert window._load_reference_file(Gio.File.new_for_path(str(ref_path))) is True
        window.subtitle_list.select_entry(1)
        _pump()

        assert window.review_stack.get_visible_child_name() == "subtitles"
        assert window.editor_panel.reference_card.get_visible() is True

        provider = get_provider("google_free")
        called_indices: list[int] = []

        def fake_translate_batch(cues, settings, api_key, cancel_event=None):
            called_indices.extend(c.index for c in cues)
            return {c.index: f"[FR] {c.text}" for c in cues}

        monkeypatch.setattr(provider, "translate_batch", fake_translate_batch)

        window.editor_panel.ref_translate_btn.emit("clicked")
        panel = window._translation_panel
        assert panel is not None
        _wait_until(lambda: not panel.is_running)

        assert called_indices == [1]
        assert window.document.entries[0].text == "Hello world"
        assert window.document.entries[1].text == "[FR] How are you?"
        assert window.document.entries[2].text == "Good morning"
        assert window.editor_panel.reference_status_pill.get_text() == "Translated"

    def test_load_external_reference_and_clear_reference(self, window, tmp_path):
        _open_temp_file(window, tmp_path, "translated.srt", SRT_SAMPLE)
        ref_path = tmp_path / "english_source.srt"
        ref_path.write_text(SRT_EXTERNAL_REF, encoding="utf-8")

        window.subtitle_list.select_entry(0)
        _pump()

        # Loading an external reference shows reference_card immediately even without running translation.
        assert window._load_reference_file(Gio.File.new_for_path(str(ref_path))) is True
        _pump()

        assert window._translation_session.is_active is True
        assert window._translation_session.reference_path == str(ref_path)
        assert window.lookup_action("clear-reference").get_enabled() is True
        assert window.lookup_action("toggle-reference").get_enabled() is True
        assert window.editor_panel.reference_card.get_visible() is True
        assert (
            window.editor_panel.reference_title.get_text()
            == "Reference (english_source.srt)"
        )
        assert window.editor_panel.get_reference_text() == "Reference line one"
        assert window.editor_panel.ref_revert_btn.get_sensitive() is True

        # With an external reference file, navigating to any matched cue shows its reference.
        window.subtitle_list.select_entry(1)
        _pump()
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.get_reference_text() == "Reference line two"
        assert window.lookup_action("toggle-reference").get_enabled() is True

        # Clearing reference hides the reference card and disables clear/toggle actions.
        _activate(window, "clear-reference")
        assert window._translation_session.is_active is False
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.editor_panel.get_reference_text() is None
        assert window.lookup_action("clear-reference").get_enabled() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False

    def test_multi_selection_sync_and_translate_selected_action(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "multi.srt", SRT_SAMPLE)

        # Selecting multiple rows in SubtitleListView and invoking win.translate
        # pre-checks those rows and automatically switches Scope to "selected".
        window.subtitle_list.select_entry(0)
        window.subtitle_list.select_entry(2, clear_others=False)
        _pump()
        assert window.subtitle_list.get_selected_positions() == [0, 2]

        _activate(window, "translate")
        panel = window._translation_panel
        assert panel is not None
        assert panel.get_selected_indices() == [0, 2]
        assert panel.selected_scope == "selected"
        assert panel.translate_button.get_label() == "Translate 2 Selected"
        assert panel._rows_by_index[0].check_button.get_active() is True
        assert panel._rows_by_index[1].check_button.get_active() is False
        assert panel._rows_by_index[2].check_button.get_active() is True

        # Close while untouched, switch to a single selected row, and reset Scope to "all".
        panel.close()
        _pump()
        panel.scope_dropdown.set_selected(0)
        assert panel.selected_scope == "all"

        window.subtitle_list.select_entry(1, clear_others=True)
        _pump()
        assert window.subtitle_list.get_selected_positions() == [1]

        # Right-click "Translate Selected…" (win.translate-selected) forces Scope to "selected"
        # even for a single selected row.
        _activate(window, "translate-selected")
        assert window.review_stack.get_visible_child_name() == "translation"
        assert panel.get_selected_indices() == [1]
        assert panel.selected_scope == "selected"
        assert panel.translate_button.get_label() == "Translate 1 Selected"

        # Running translation translates ONLY cue #1.
        called_indices: list[int] = []
        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: (
                called_indices.extend(c.index for c in cues)
                or {c.index: f"[DE] {c.text}" for c in cues}
            ),
        )
        assert panel.start_translation() is True
        _wait_until(lambda: not panel.is_running)

        assert called_indices == [1]
        assert window.document.entries[0].text == "Hello world"
        assert window.document.entries[1].text == "[DE] How are you?"
        assert window.document.entries[2].text == "Good morning"

    def test_translation_panel_row_navigation_preserves_checked_checkboxes(
        self, window, tmp_path, monkeypatch
    ):
        four_line_srt = (
            "1\n00:00:01,000 --> 00:00:02,000\nLine one\n\n"
            "2\n00:00:03,000 --> 00:00:04,000\nLine two\n\n"
            "3\n00:00:05,000 --> 00:00:06,000\nLine three\n\n"
            "4\n00:00:07,000 --> 00:00:08,000\nLine four\n"
        )
        _open_temp_file(window, tmp_path, "four.srt", four_line_srt)
        window.subtitle_list.select_entry(0)
        _pump()

        _activate(window, "translate")
        panel = window._translation_panel
        assert panel is not None

        # Check rows 0, 2, 3 via their checkboxes inside TranslationPanel.
        panel._rows_by_index[0].check_button.set_active(True)
        panel._rows_by_index[2].check_button.set_active(True)
        panel._rows_by_index[3].check_button.set_active(True)
        _pump()

        assert panel.get_selected_indices() == [0, 2, 3]
        assert panel.selected_scope == "selected"
        assert panel.translate_button.get_label() == "Translate 3 Selected"

        # Clicking row 1's body navigates EditorPanel to row 1 without wiping the 3 checked boxes!
        panel.cue_list_box.emit("row-activated", panel._rows_by_index[1])
        _pump()

        assert window.editor_panel.current_position == 1
        assert window.subtitle_list.get_selected_positions() == [1]
        assert panel.get_selected_indices() == [0, 2, 3]
        assert panel._rows_by_index[0].check_button.get_active() is True
        assert panel._rows_by_index[1].check_button.get_active() is False
        assert panel._rows_by_index[2].check_button.get_active() is True
        assert panel._rows_by_index[3].check_button.get_active() is True
        assert panel.translate_button.get_label() == "Translate 3 Selected"

        # Starting translation translates ONLY the 3 checked rows (leaving previewed row 1 untouched).
        called_indices: list[int] = []
        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: (
                called_indices.extend(c.index for c in cues)
                or {c.index: f"[IT] {c.text}" for c in cues}
            ),
        )
        assert panel.start_translation() is True
        _wait_until(lambda: not panel.is_running)

        assert called_indices == [0, 2, 3]
        assert window.document.entries[0].text == "[IT] Line one"
        assert window.document.entries[1].text == "Line two"
        assert window.document.entries[2].text == "[IT] Line three"
        assert window.document.entries[3].text == "[IT] Line four"

    def test_export_translated_copy_preserves_document_file_path(
        self, window, tmp_path, monkeypatch
    ):
        orig_path = _open_temp_file(window, tmp_path, "movie.en.srt", SRT_SAMPLE)
        window._apply_translations(
            {0: "مرحبا بالعالم", 1: "كيف حالك؟", 2: "صباح الخير"},
            [],
            "Translate 3 subtitles to Arabic",
        )
        window._on_translation_settings_changed(
            TranslationSettings(provider="google_free", target_language="ar")
        )

        # Verify _on_export_translated initializes Gtk.FileDialog with suggested filename.
        captured_initial_names: list[str] = []

        class FakeFileDialog:
            def set_title(self, _title):
                pass

            def set_filters(self, _filters):
                pass

            def set_default_filter(self, _flt):
                pass

            def set_initial_name(self, name):
                captured_initial_names.append(name)

            def set_initial_folder(self, _folder):
                pass

            def save(self, _parent, _cancellable, _cb):
                pass

        monkeypatch.setattr(Gtk, "FileDialog", FakeFileDialog)
        _activate(window, "export-translated")
        assert captured_initial_names == ["movie.ar.srt"]

        # Perform actual atomic export to a temp path.
        export_path = tmp_path / "movie.ar.srt"
        window.toasts.clear()
        assert window._export_translated_to_path(str(export_path)) is True

        # Exported file exists with UTF-8 translated text, while document path is unchanged.
        assert export_path.is_file()
        exported_text = export_path.read_text(encoding="utf-8")
        assert "مرحبا بالعالم" in exported_text
        assert "صباح الخير" in exported_text
        assert window.document.file_path == str(orig_path)
        assert window.current_file == str(orig_path)
        assert any("movie.ar.srt" in t for t in window.toasts)

    def test_open_preferences_on_translation_page_refreshes_api_key_notice(
        self, window, tmp_path
    ):
        _open_temp_file(window, tmp_path, "prefs.srt", SRT_SAMPLE)
        _activate(window, "translate")
        panel = window._translation_panel

        # Switch to OpenAI (requires key) with no key configured.
        openai_settings = TranslationSettings(
            provider="openai_compat",
            openai_preset="openai",
        )
        panel.set_settings(openai_settings)
        window._on_translation_settings_changed(openai_settings)
        assert panel.api_key_notice.get_visible() is True

        # Clicking Configure Key opens PreferencesDialog directly on "translation" page.
        panel.configure_key_button.emit("clicked")
        _pump()
        prefs_dlg = window._preferences_dialog
        assert prefs_dlg is not None
        assert prefs_dlg.get_visible_page_name() == "translation"

        # Configure API key inside PreferencesDialog and close -> notice disappears.
        prefs_dlg.api_key_row.set_text("sk-test-integration-key-12345")
        _pump()
        prefs_dlg.force_close()
        _pump()

        assert window._preferences_dialog is None
        assert panel.api_key_notice.get_visible() is False

    def test_document_switch_cancels_active_translation_and_resets_session(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "cancel.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()
        _activate(window, "translate")
        panel = window._translation_panel

        started = threading.Event()
        unblock = threading.Event()

        def blocking_translate(cues, settings, api_key, cancel_event=None):
            started.set()
            while not unblock.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    break
                time.sleep(0.01)
            return {}

        monkeypatch.setattr(
            get_provider("google_free"), "translate_batch", blocking_translate
        )

        assert panel.start_translation() is True
        assert started.wait(timeout=2.0)
        assert panel.is_running is True

        # Switching to a new document cancels active run, closes panel, clears reference.
        window._create_new_document()
        unblock.set()
        _pump()

        assert window._translation_panel is None
        assert window._translation_session.is_active is False
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.review_stack.get_visible_child_name() == "subtitles"

    def test_document_switch_mid_run_never_corrupts_new_document_with_partial_batch(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "doc_a.srt", SRT_SAMPLE)
        doc_a = window.document
        window.subtitle_list.select_entry(0)
        _pump()
        _activate(window, "translate")
        panel = window._translation_panel

        # Force 2 batches (batch_size=1) so batch 1 completes before doc switch
        # while batch 2 is blocked in-flight.
        batch1_settings = TranslationSettings(
            provider="google_free",
            target_language="es",
            batch_size=1,
        )
        panel.set_settings(batch1_settings)
        window._on_translation_settings_changed(batch1_settings)

        batch2_started = threading.Event()
        release_batch2 = threading.Event()
        worker_finished = threading.Event()
        call_count = 0

        def two_batch_translate(cues, settings, api_key, cancel_event=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return {c.index: f"DOC_A_TRANSLATED_{c.index}" for c in cues}
            batch2_started.set()
            release_batch2.wait(timeout=3.0)
            worker_finished.set()
            return {c.index: f"DOC_A_LATE_{c.index}" for c in cues}

        monkeypatch.setattr(
            get_provider("google_free"), "translate_batch", two_batch_translate
        )

        assert panel.start_translation() is True
        assert batch2_started.wait(timeout=2.0)

        # Structural mutating actions are disabled while translating.
        for action_name in (
            "add-entry",
            "remove-entry",
            "duplicate-entry",
            "split-entry",
            "sort-by-time",
            "convert-to-ass",
            "replace",
            "undo",
            "redo",
        ):
            assert window.lookup_action(action_name).get_enabled() is False, action_name

        # Switch to a completely different document while batch 2 is still in-flight!
        doc_b_content = (
            "1\n00:00:01,000 --> 00:00:02,000\nFresh Doc B line 1\n\n"
            "2\n00:00:03,000 --> 00:00:04,000\nFresh Doc B line 2\n"
        )
        _open_temp_file(window, tmp_path, "doc_b.srt", doc_b_content)
        doc_b = window.document
        assert doc_b is not doc_a

        # Release the old worker and drain all queued GLib idle callbacks.
        release_batch2.set()
        assert worker_finished.wait(timeout=2.0)
        _pump(40)

        # Doc B must remain 100% untouched by Doc A's late/partial translation!
        assert doc_b.entries[0].text == "Fresh Doc B line 1"
        assert doc_b.entries[1].text == "Fresh Doc B line 2"
        assert doc_b.modified is False
        # Guard in _apply_translations also rejects stale source_document explicitly.
        assert (
            window._apply_translations(
                {0: "Stale"}, [], "Stale", source_document=doc_a
            )
            is False
        )
        assert doc_b.entries[0].text == "Fresh Doc B line 1"
        # Structural actions are re-enabled once the new idle document is active.
        assert window.lookup_action("add-entry").get_enabled() is True

    def test_untouched_panel_manual_and_transform_edits_do_not_poison_session(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "untouched_edit.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        _activate(window, "translate")
        panel = window._translation_panel
        assert window.lookup_action("clear-reference").get_enabled() is False
        assert panel.clear_reference_button.get_sensitive() is False

        # Manual typing edit and Transform Text on untouched cues must NOT mark EDITED.
        window._on_text_changed(window.editor_panel, 0, "Hello world!")
        _pump()
        window.subtitle_list.select_entry(1)
        _pump()
        _activate(window, "transform-case-upper")

        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.UNTRANSLATED
        )
        assert (
            window._translation_session.get_status(window.document.entries[1])
            == CueStatus.UNTRANSLATED
        )
        assert window._has_meaningful_reference() is False
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False
        assert window.lookup_action("clear-reference").get_enabled() is False
        assert panel.clear_reference_button.get_sensitive() is False

        # Closing TranslationPanel drops the untouched session cleanly.
        panel.close()
        _pump()
        assert window._translation_session.is_active is False

        # Reopening TranslationPanel stays clean (no bogus [Edited] reference card).
        window.subtitle_list.select_entry(0)
        _pump()
        _activate(window, "translate")
        assert window.editor_panel.reference_card.get_visible() is False

        # Translating cue #0 now snapshots the post-edit text as its original reference.
        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[ES] {c.text}" for c in cues
            },
        )
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.get_reference_text() == "Hello world!"

    def test_revert_then_normal_edit_and_unrelated_timing_undo_never_pops_reference(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "zombie_timing.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[ES] {c.text}" for c in cues
            },
        )
        _activate(window, "translate")
        panel = window._translation_panel
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)
        panel.close()
        _pump()

        # Revert cue #0 -> reference card auto-hides.
        window.editor_panel.ref_revert_btn.emit("clicked")
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False

        # Ordinary manual edit on untouched cue #1 stays UNTRANSLATED & card hidden.
        window.subtitle_list.select_entry(1)
        _pump()
        window._on_text_changed(window.editor_panel, 1, "How are you doing?")
        _pump()
        assert (
            window._translation_session.get_status(window.document.entries[1])
            == CueStatus.UNTRANSLATED
        )
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False

        # Unrelated timing edit + Undo on cue #2 must NEVER pop open reference_card.
        window._on_timing_changed(
            window.editor_panel,
            2,
            TimeCode.from_milliseconds(7100),
            TimeCode.from_milliseconds(9100),
        )
        _pump()
        _activate(window, "undo")
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False

    def test_close_panel_mid_run_cancel_cleans_up_untouched_session(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "mid_cancel.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        started = threading.Event()

        def clean_cancel_translate(cues, settings, api_key, cancel_event=None):
            started.set()
            while not (cancel_event is not None and cancel_event.is_set()):
                time.sleep(0.01)
            raise TranslationCancelledError("cancelled")

        monkeypatch.setattr(
            get_provider("google_free"), "translate_batch", clean_cancel_translate
        )

        _activate(window, "translate")
        panel = window._translation_panel
        assert panel.start_translation() is True
        assert started.wait(timeout=2.0)

        # Closing panel mid-run cancels the worker; once finished with 0 results,
        # the untouched session must be cleaned up completely.
        panel.close()
        _wait_until(lambda: not panel.is_running)
        _pump()

        assert window._translation_session.is_active is False
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("clear-reference").get_enabled() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False

    def test_undo_all_while_panel_open_close_then_redo_preserves_session_and_reference(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "undo_open_close.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[ES] {c.text}" for c in cues
            },
        )
        _activate(window, "translate")
        panel = window._translation_panel
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)

        # Undo while TranslationPanel is STILL open, then close panel.
        _activate(window, "undo")
        assert window.document.entries[0].text == "Hello world"
        assert window.editor_panel.reference_card.get_visible() is False

        panel.close()
        _pump()
        # Session stays parked silently while translation remains in redo history.
        assert window._translation_session.is_active is True
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False
        assert window.lookup_action("clear-reference").get_enabled() is False

        # Redoing restores the translation AND the Original Reference card!
        _activate(window, "redo")
        assert window.document.entries[0].text == "[ES] Hello world"
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.get_reference_text() == "Hello world"
        assert window.editor_panel.reference_status_pill.get_text() == "Translated"
        assert window.lookup_action("toggle-reference").get_enabled() is True
        assert window.lookup_action("toggle-reference").get_state().get_boolean() is True

        # Undoing again and making a new edit drops redo history -> cleans parked session.
        _activate(window, "undo")
        assert window.editor_panel.reference_card.get_visible() is False
        window._on_text_changed(window.editor_panel, 1, "Fresh edit clearing redo")
        _pump()
        assert window._translation_session.is_active is False

    def test_dismiss_with_x_reshows_on_failed_skipped_and_identical_translation(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "dismiss_outcomes.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        provider = get_provider("google_free")
        monkeypatch.setattr(
            provider,
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[ES] {c.text}" for c in cues
            },
        )
        _activate(window, "translate")
        panel = window._translation_panel
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)
        assert window.editor_panel.reference_card.get_visible() is True

        # Dismiss with ×, then run an identical-text translation on cue #1 -> card re-shows!
        window.editor_panel.ref_close_btn.emit("clicked")
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False

        window.subtitle_list.select_entry(1)
        _pump()
        monkeypatch.setattr(
            provider,
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: c.text for c in cues
            },
        )
        assert panel.translate_single_cue(1) is True
        _wait_until(lambda: not panel.is_running)
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.reference_status_pill.get_text() == "Translated"
        assert window.editor_panel.ref_revert_btn.get_sensitive() is True

        # Dismiss with × again, then run a failed translation on cue #2 -> card re-shows!
        window.editor_panel.ref_close_btn.emit("clicked")
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False

        window.subtitle_list.select_entry(2)
        _pump()

        def failing_translate(cues, settings, api_key, cancel_event=None):
            raise TranslationError("HTTP 429: Rate limit")

        monkeypatch.setattr(provider, "translate_batch", failing_translate)
        assert panel.translate_single_cue(2) is True
        _wait_until(lambda: not panel.is_running)
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.reference_status_pill.get_text() == "Failed"
        assert (
            window.editor_panel.reference_status_pill.get_tooltip_text()
            == "HTTP 429: Rate limit"
        )

        # Dismiss with × again, then run a skipped translation (comment cue) -> card re-shows!
        window.editor_panel.ref_close_btn.emit("clicked")
        _pump()
        assert window.editor_panel.reference_card.get_visible() is False

        window.document.entries[2].is_comment = True
        assert panel.translate_single_cue(2) is True
        _wait_until(lambda: not panel.is_running)
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.reference_status_pill.get_text() == "Skipped"

    def test_transform_find_replace_and_compat_fix_update_status_and_autohide(
        self, window, tmp_path, monkeypatch
    ):
        from gsub.commands.subtitle_commands import TransformTextCommand
        from gsub.parsers.ass_validator import CompatIssue, CompatSeverity

        _open_temp_file(window, tmp_path, "transform_ref.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[ES] {c.text}" for c in cues
            },
        )
        _activate(window, "translate")
        panel = window._translation_panel
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)
        panel.close()
        _pump()

        # Transform Text -> UPPERCASE transitions Translated -> Edited.
        _activate(window, "transform-case-upper")
        assert window.document.entries[0].text == "[ES] HELLO WORLD"
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.EDITED
        )
        assert window.editor_panel.reference_status_pill.get_text() == "Edited"

        # Find & Replace / _execute_edit_command back to original auto-hides reference_card.
        restore_cmd = TransformTextCommand(
            window.document, [0], lambda _t, _f: "Hello world", "Replace back"
        )
        assert window._execute_edit_command(restore_cmd) is True
        _pump()
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.UNTRANSLATED
        )
        assert window.editor_panel.reference_card.get_visible() is False
        assert window.lookup_action("toggle-reference").get_enabled() is False

        # Compatibility auto-fix on a translated ASS cue also flips Translated -> Edited.
        _open_temp_file(window, tmp_path, "compat_ref.ass", ASS_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()
        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: r"{\fsp4}مرحبا بالعالم" for c in cues
            },
        )
        _activate(window, "translate")
        panel = window._translation_panel
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)
        panel.close()
        _pump()
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.TRANSLATED
        )

        issue = CompatIssue(
            severity=CompatSeverity.WARNING,
            code="rtl-spacing",
            message="Strip \\fsp",
            location="Dialogue #1",
            entry_index=window.document.entries[0].index,
            fix={"kind": "spacing", "entry_index": window.document.entries[0].index},
        )
        window._apply_compat_fix(issue)
        _pump()
        assert r"\fsp" not in window.document.entries[0].text
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.EDITED
        )
        assert window.editor_panel.reference_status_pill.get_text() == "Edited"

    def test_mid_run_unflushed_editor_typing_does_not_clobber_translated_status(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "mid_typing.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        started = threading.Event()
        release = threading.Event()

        def slow_translate(cues, settings, api_key, cancel_event=None):
            started.set()
            release.wait(timeout=3.0)
            return {c.index: f"[FR] {c.text}" for c in cues}

        monkeypatch.setattr(
            get_provider("google_free"), "translate_batch", slow_translate
        )

        _activate(window, "translate")
        panel = window._translation_panel
        assert panel.translate_single_cue(0) is True
        assert started.wait(timeout=2.0)

        # User types in EditorPanel while translation runs (creating a pending debounced edit).
        window.editor_panel.text_buffer.set_text("User typed mid-run")
        assert window.editor_panel._pending_text == "User typed mid-run"

        release.set()
        _wait_until(lambda: not panel.is_running)

        assert window.document.entries[0].text == "[FR] Hello world"
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.TRANSLATED
        )
        assert window.editor_panel.reference_status_pill.get_text() == "Translated"

    def test_chained_translation_undo_once_keeps_translated_status(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "chained.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        provider = get_provider("google_free")
        monkeypatch.setattr(
            provider,
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[ES] {c.text}" for c in cues
            },
        )
        _activate(window, "translate")
        panel = window._translation_panel
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)

        monkeypatch.setattr(
            provider,
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[FR] {c.text}" for c in cues
            },
        )
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)
        assert window.document.entries[0].text == "[FR] [ES] Hello world"
        assert window.editor_panel.get_reference_text() == "Hello world"

        # Undoing the 2nd translation restores the 1st translation with Translated (not Edited) status.
        _activate(window, "undo")
        assert window.document.entries[0].text == "[ES] Hello world"
        assert window.editor_panel.get_reference_text() == "Hello world"
        assert (
            window._translation_session.get_status(window.document.entries[0])
            == CueStatus.TRANSLATED
        )
        assert window.editor_panel.reference_status_pill.get_text() == "Translated"

    def test_failed_recovery_rollback_preserves_active_translation_session(
        self, window, tmp_path, monkeypatch
    ):
        from gsub.recovery import RecoverySession

        _open_temp_file(window, tmp_path, "recovery_ref.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[ES] {c.text}" for c in cues
            },
        )
        _activate(window, "translate")
        panel = window._translation_panel
        assert panel.translate_single_cue(0) is True
        _wait_until(lambda: not panel.is_running)
        panel.close()
        _pump()

        orig_set_document = window.subtitle_list.set_document
        raised = {"done": False}

        def boom_once(doc):
            if not raised["done"]:
                raised["done"] = True
                raise RuntimeError("Simulated recovery UI failure")
            return orig_set_document(doc)

        monkeypatch.setattr(window.subtitle_list, "set_document", boom_once)

        bad_doc = SubtitleDocument(
            format=SubtitleFormat.SRT,
            entries=[
                SubtitleEntry(
                    1,
                    TimeCode.from_milliseconds(0),
                    TimeCode.from_milliseconds(1000),
                    "Recovered line",
                )
            ],
        )
        assert window._restore_recovery(RecoverySession(editor=bad_doc, batch=[])) is False
        _pump()

        # Active translation session and Original Reference card survive rollback intact!
        assert window._translation_session.is_active is True
        assert window.document.entries[0].text == "[ES] Hello world"
        assert (
            window._translation_session.get_original_text(window.document.entries[0], 0)
            == "Hello world"
        )
        assert window.editor_panel.reference_card.get_visible() is True
        assert window.editor_panel.get_reference_text() == "Hello world"
        assert window.lookup_action("toggle-reference").get_enabled() is True


class TestBatchTranslationIntegration:
    def test_batch_translate_no_selection_shows_toast(self, window):
        window._navigate_to_batch()
        window.toasts.clear()

        window.batch_operations.emit("translate-requested")
        _pump()

        assert window._batch_translate_dialog is None
        assert any("Select at least one file to translate" in t for t in window.toasts)

    def test_batch_translate_preferences_refresh_and_multi_file_undo_redo(
        self, window, tmp_path, monkeypatch
    ):
        f1 = tmp_path / "ep01.srt"
        f2 = tmp_path / "ep02.srt"
        f1.write_text(SRT_SAMPLE, encoding="utf-8")
        f2.write_text(
            "1\n00:00:01,000 --> 00:00:02,500\nSee you soon\n",
            encoding="utf-8",
        )

        window.open_batch_files([Gio.File.new_for_path(str(f1)), Gio.File.new_for_path(str(f2))])
        _pump()
        items = window.batch_file_list.get_selected_files()
        assert len(items) == 2
        orig_texts_0 = [e.text for e in items[0].document.entries]
        orig_texts_1 = [e.text for e in items[1].document.entries]

        # Trigger batch translate dialog via BatchOperationsPanel signal.
        window.batch_operations.emit("translate-requested")
        _pump()
        dialog = window._batch_translate_dialog
        assert dialog is not None

        # Switching to OpenAI without a key shows warning; configuring via Preferences hides it.
        dialog.set_selected_provider("openai_compat")
        _pump()
        assert dialog.api_key_warning_row.get_visible() is True
        assert dialog.translate_button.get_sensitive() is False

        dialog.configure_key_button.emit("clicked")
        _pump()
        prefs_dlg = window._preferences_dialog
        assert prefs_dlg is not None
        assert prefs_dlg.get_visible_page_name() == "translation"
        prefs_dlg.api_key_row.set_text("sk-batch-key-99999")
        _pump()
        prefs_dlg.force_close()
        _pump()

        assert dialog.api_key_warning_row.get_visible() is False
        assert dialog.translate_button.get_sensitive() is True

        # Switch to google_free + target Spanish and execute batch translation.
        dialog.set_selected_provider("google_free")
        dialog.set_target_language("es")
        _pump()

        monkeypatch.setattr(
            get_provider("google_free"),
            "translate_batch",
            lambda cues, settings, api_key, cancel_event=None: {
                c.index: f"[ES] {c.text}" for c in cues
            },
        )

        window.toasts.clear()
        assert dialog.start_translation() is True
        _wait_until(lambda: not dialog.is_running())

        # Close dialog so window actions (Ctrl+Z / Ctrl+Shift+Z) are active.
        dialog.force_close()
        _pump()
        assert window._batch_translate_dialog is None

        # Both batch files updated, marked modified, and persisted settings saved.
        assert [e.text for e in items[0].document.entries] == [
            f"[ES] {t}" for t in orig_texts_0
        ]
        assert [e.text for e in items[1].document.entries] == [
            f"[ES] {t}" for t in orig_texts_1
        ]
        assert all(item.modified and item.document.modified for item in items)
        assert window.batch_save_btn.get_sensitive() is True
        assert window.batch_command_manager.can_undo() is True
        assert any("Translated 2 file(s)" in t for t in window.toasts)

        saved_prefs = load_preferences(window._get_config_dir())
        assert saved_prefs.translation_settings.target_language == "es"

        # Single batch undo restores BOTH files and clears modified flags.
        _activate(window, "undo")
        assert [e.text for e in items[0].document.entries] == orig_texts_0
        assert [e.text for e in items[1].document.entries] == orig_texts_1
        assert all(not item.modified and not item.document.modified for item in items)
        assert window.batch_save_btn.get_sensitive() is False

        # Single batch redo re-applies translations to BOTH files and marks modified.
        _activate(window, "redo")
        assert [e.text for e in items[0].document.entries] == [
            f"[ES] {t}" for t in orig_texts_0
        ]
        assert [e.text for e in items[1].document.entries] == [
            f"[ES] {t}" for t in orig_texts_1
        ]
        assert all(item.modified and item.document.modified for item in items)
        assert window.batch_save_btn.get_sensitive() is True


class TestTranslationWindowLifecycleAndGuards:
    def test_close_window_mid_translation_does_not_mutate_or_rearm_recovery(
        self, app_window, tmp_path, monkeypatch
    ):
        main_win, _main_cfg = app_window
        app = main_win.get_application()
        temp_cfg = tmp_path / "close-mid-run-cfg"
        temp_cfg.mkdir()

        temp_win = GsubWindow(application=app)
        temp_win._get_config_dir = lambda: str(temp_cfg)
        temp_win.errors = []
        temp_win.toasts = []
        temp_win._show_error = temp_win.errors.append
        temp_win._show_toast = temp_win.toasts.append
        temp_win.video_player = StubPlayer()

        secret_dir = tmp_path / "close-secrets"
        secret_dir.mkdir()
        temp_win._secret_store = SecretStore(
            config_dir=str(secret_dir), enable_keyring=False
        )
        temp_win._translation_service = TranslationService(
            secret_store=temp_win._secret_store
        )

        temp_win.present()
        _pump()

        _open_temp_file(temp_win, tmp_path, "closing.srt", SRT_SAMPLE)
        doc = temp_win.document
        orig_texts = [e.text for e in doc.entries]
        assert doc.modified is False

        _activate(temp_win, "translate")
        panel = temp_win._translation_panel
        assert panel is not None

        started = threading.Event()
        release = threading.Event()
        worker_done = threading.Event()

        def slow_translate(cues, settings, api_key, cancel_event=None):
            started.set()
            release.wait(timeout=3.0)
            worker_done.set()
            return {c.index: f"[LATE] {c.text}" for c in cues}

        monkeypatch.setattr(
            get_provider("google_free"), "translate_batch", slow_translate
        )

        try:
            assert panel.start_translation() is True
            assert started.wait(timeout=2.0)

            # Simulate clicking X / Gtk.Window.close() (bypasses Python destroy()).
            temp_win.close()
            _pump(15)

            assert temp_win._window_closing is True
            assert temp_win._recovery_timer is None
            assert temp_win._recovery_debounce_id is None
            assert panel.document is None

            # Let the in-flight worker finish and drain every queued GLib idle callback.
            release.set()
            assert worker_done.wait(timeout=2.0)
            _pump(40)

            # Late callbacks must never mutate the closed document or re-arm recovery.
            assert [e.text for e in doc.entries] == orig_texts
            assert doc.modified is False
            assert temp_win._recovery_debounce_id is None

            # Direct late _apply_translations call is also rejected cleanly.
            assert temp_win._apply_translations({0: "Mutated"}, [], "Late") is False
            assert [e.text for e in doc.entries] == orig_texts
            assert temp_win._recovery_debounce_id is None
        finally:
            release.set()
            temp_win._stop_recovery_timer()
            if temp_win.get_realized():
                temp_win.destroy()

    def test_concurrent_ass_quality_and_timeline_mutations_blocked_while_translating(
        self, window, tmp_path, monkeypatch
    ):
        from gsub.commands.subtitle_commands import TransformTextCommand

        _open_temp_file(window, tmp_path, "concurrent.ass", ASS_SAMPLE)
        window.subtitle_list.select_entry(0)
        window.current_video_file = str(tmp_path / "dummy.mkv")
        window._update_document_actions()
        _pump()

        gated_actions = (
            "ass-info",
            "ass-styles",
            "bulk-apply-style",
            "batch-style-props",
            "quality-check",
            "set-start-here",
            "set-end-here",
        )
        for name in gated_actions:
            assert window.lookup_action(name).get_enabled() is True, name

        _activate(window, "translate")
        panel = window._translation_panel
        assert panel is not None

        started = threading.Event()
        release = threading.Event()

        def slow_translate(cues, settings, api_key, cancel_event=None):
            started.set()
            release.wait(timeout=3.0)
            return {c.index: f"[FR] {c.text}" for c in cues}

        monkeypatch.setattr(
            get_provider("google_free"), "translate_batch", slow_translate
        )

        orig_count = len(window.document.entries)
        orig_start_0 = window.document.entries[0].start_time.total_milliseconds
        orig_end_0 = window.document.entries[0].end_time.total_milliseconds
        orig_start_1 = window.document.entries[1].start_time.total_milliseconds
        orig_text_0 = window.document.entries[0].text

        assert panel.translate_single_cue(2) is True
        assert started.wait(timeout=2.0)
        _pump()

        try:
            for name in gated_actions:
                assert window.lookup_action(name).get_enabled() is False, name

            # QualityPanel quick-fix path (_execute_edit_command) is blocked.
            quick_fix_cmd = TransformTextCommand(
                window.document, [0], lambda _t, _f: "QuickFix", "Quick fix"
            )
            assert window._execute_edit_command(quick_fix_cmd) is False
            assert window.document.entries[0].text == orig_text_0

            # Timeline mutation handlers return early without mutating document.
            window._on_region_adjusted(window.video_player, 0, 500, 2500)
            window._on_regions_adjusted(
                window.video_player, [(0, 600, 2600), (1, 3500, 5500)]
            )
            window._on_region_created(window.video_player, 10000, 12000)

            assert len(window.document.entries) == orig_count
            assert window.document.entries[0].start_time.total_milliseconds == orig_start_0
            assert window.document.entries[0].end_time.total_milliseconds == orig_end_0
            assert window.document.entries[1].start_time.total_milliseconds == orig_start_1
            assert window.command_manager.can_undo() is False
        finally:
            release.set()
            _wait_until(lambda: not panel.is_running)

        # Once translation finishes, actions are re-enabled.
        for name in gated_actions:
            assert window.lookup_action(name).get_enabled() is True, name

    def test_open_preferences_with_translation_provider_does_not_overwrite_default(
        self, window, tmp_path
    ):
        from gsub.preferences import save_preferences
        from gsub.translation.models import PROVIDER_ORDER

        base_prefs = AppPreferences(
            translation_settings=TranslationSettings(provider="google_free")
        )
        save_preferences(base_prefs, window._get_config_dir())
        window._apply_preferences(base_prefs, sync_player_prefs=False)

        dialog = window._open_preferences(
            initial_page="translation", translation_provider="deepl"
        )
        _pump()
        try:
            assert dialog is window._preferences_dialog
            assert dialog.get_visible_page_name() == "translation"
            assert (
                PROVIDER_ORDER[int(dialog.translation_provider_row.get_selected())]
                == "deepl"
            )
            # Saved default provider on disk and in memory remains google_free.
            assert window._preferences.translation_settings.provider == "google_free"
            saved = load_preferences(window._get_config_dir())
            assert saved.translation_settings.provider == "google_free"
        finally:
            dialog.force_close()
            _pump()

        assert window._preferences_dialog is None
        assert load_preferences(window._get_config_dir()).translation_settings.provider == "google_free"

    def test_open_preferences_and_batch_translate_reentrancy_guards(
        self, window, tmp_path
    ):
        from gsub.translation.models import PROVIDER_ORDER

        # 1. Calling _open_preferences while already open reuses the existing dialog.
        first_prefs = window._open_preferences(initial_page="general")
        _pump()
        assert first_prefs is window._preferences_dialog
        assert first_prefs.get_visible_page_name() == "general"

        second_prefs = window._open_preferences(
            initial_page="translation", translation_provider="deepl"
        )
        _pump()
        try:
            assert second_prefs is first_prefs
            assert window._preferences_dialog is first_prefs
            assert first_prefs.get_visible_page_name() == "translation"
            assert (
                PROVIDER_ORDER[int(first_prefs.translation_provider_row.get_selected())]
                == "deepl"
            )
            assert window._preferences.translation_settings.provider == "google_free"
        finally:
            first_prefs.force_close()
            _pump()
        assert window._preferences_dialog is None

        # 2. Calling _on_batch_translate_requested twice reuses the open dialog.
        f1 = tmp_path / "reentrant.srt"
        f1.write_text(SRT_SAMPLE, encoding="utf-8")
        window.open_batch_files([Gio.File.new_for_path(str(f1))])
        _pump()

        window._on_batch_translate_requested()
        _pump()
        first_batch = window._batch_translate_dialog
        assert first_batch is not None

        window._on_batch_translate_requested()
        _pump()
        try:
            assert window._batch_translate_dialog is first_batch
        finally:
            first_batch.force_close()
            _pump()
        assert window._batch_translate_dialog is None

    def test_translation_settings_change_is_lightweight_without_restarting_subsystems(
        self, window, monkeypatch
    ):
        calls: list[str] = []
        monkeypatch.setattr(
            window, "_update_recovery_timer", lambda: calls.append("recovery")
        )
        monkeypatch.setattr(
            window.editor_panel,
            "set_spellcheck_settings",
            lambda **kwargs: calls.append("spellcheck"),
        )
        monkeypatch.setattr(
            window.editor_panel,
            "set_quality_settings",
            lambda *a, **kw: calls.append("quality"),
        )
        monkeypatch.setattr(
            window, "_refresh_recent_files", lambda: calls.append("recent")
        )

        # 1. TranslationPanel settings update persists without touching unrelated subsystems.
        updated_ts = TranslationSettings(
            provider="google_free",
            target_language="es",
            custom_instructions="Keep dialogue concise",
            glossary="Hero=Héroe",
        )
        window._on_translation_settings_changed(updated_ts)
        assert calls == []
        saved = load_preferences(window._get_config_dir())
        assert saved.translation_settings.custom_instructions == "Keep dialogue concise"
        assert saved.translation_settings.glossary == "Hero=Héroe"

        # 2. PreferencesDialog live callback with only translation_settings changed also
        # skips recovery timer, spellcheck, quality, and recent files.
        updated_prefs = AppPreferences.from_dict(window._preferences.to_dict())
        updated_prefs.translation_settings = TranslationSettings(
            provider="google_free",
            target_language="fr",
            custom_instructions="Keep dialogue concise",
            glossary="Hero=Héroe",
        )
        window._on_preferences_changed(updated_prefs)
        assert calls == []
        assert window._preferences.translation_settings.target_language == "fr"

    def test_editor_translation_finish_while_in_batch_view_preserves_batch_status_bar(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "editor_bg.srt", SRT_SAMPLE)
        window.subtitle_list.select_entry(0)
        _pump()

        f1 = tmp_path / "b1.srt"
        f2 = tmp_path / "b2.srt"
        f1.write_text(SRT_SAMPLE, encoding="utf-8")
        f2.write_text(SRT_SAMPLE, encoding="utf-8")
        window.open_batch_files([Gio.File.new_for_path(str(f1)), Gio.File.new_for_path(str(f2))])
        _pump()

        # Navigate back to editor and start a slow translation.
        window._navigate_to_editor()
        _activate(window, "translate")
        panel = window._translation_panel
        assert panel is not None

        started = threading.Event()
        release = threading.Event()

        def slow_translate(cues, settings, api_key, cancel_event=None):
            started.set()
            release.wait(timeout=3.0)
            return {c.index: f"[ES] {c.text}" for c in cues}

        monkeypatch.setattr(
            get_provider("google_free"), "translate_batch", slow_translate
        )

        assert panel.translate_single_cue(0) is True
        assert started.wait(timeout=2.0)

        # Switch to Batch view before editor translation finishes.
        window._navigate_to_batch()
        _pump()
        batch_status = window.status_bar.get_text()
        batch_title = window.title_widget.get_title()
        assert "2 files" in batch_status
        assert batch_title == "Batch Operations"

        # Finish editor translation while viewing Batch mode.
        release.set()
        _wait_until(lambda: not panel.is_running)

        assert window.document.entries[0].text == "[ES] Hello world"
        assert window.current_view == "batch"
        assert window.status_bar.get_text() == batch_status
        assert window.title_widget.get_title() == batch_title

        # Navigating back to Editor refreshes editor status & title cleanly.
        window._navigate_to_editor()
        _pump()
        assert "3 subtitles" in window.status_bar.get_text()

    def test_load_reference_response_ignores_stale_document(
        self, window, tmp_path, monkeypatch
    ):
        _open_temp_file(window, tmp_path, "ref_doc_a.srt", SRT_SAMPLE)
        doc_a = window.document
        ref_path = tmp_path / "external_ref.srt"
        ref_path.write_text(SRT_EXTERNAL_REF, encoding="utf-8")

        captured: dict[str, object] = {}

        class FakeFileDialog:
            def set_title(self, _title):
                pass

            def set_filters(self, _filters):
                pass

            def set_default_filter(self, _flt):
                pass

            def set_initial_folder(self, _folder):
                pass

            def open(self, _parent, _cancellable, callback):
                captured["dialog"] = self
                captured["callback"] = callback

            def open_finish(self, _result):
                return Gio.File.new_for_path(str(ref_path))

        monkeypatch.setattr(Gtk, "FileDialog", FakeFileDialog)
        _activate(window, "load-reference-subtitle")
        assert "callback" in captured

        # Switch to a different document before the file dialog resolves.
        _open_temp_file(
            window,
            tmp_path,
            "ref_doc_b.srt",
            "1\n00:00:01,000 --> 00:00:02,000\nDoc B cue\n",
        )
        assert window.document is not doc_a

        window.errors.clear()
        captured["callback"](captured["dialog"], None)
        _pump()

        assert window._translation_session.is_active is False
        assert window.editor_panel.reference_card.get_visible() is False
        assert any("document changed" in err.lower() for err in window.errors)

    def test_potfiles_contains_only_extractable_translation_and_subtitle_list_files(self):
        from pathlib import Path

        repo = Path(__file__).resolve().parent.parent
        potfiles = [
            line.strip()
            for line in (repo / "po" / "POTFILES.in").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert "gsub/commands/translation_commands.py" not in potfiles
        assert "gsub/translation/models.py" not in potfiles
        assert "gsub/translation/providers.py" not in potfiles
        assert "gsub/widgets/subtitle_list.py" in potfiles
