"""Unit and GTK widget tests for TranslationPanel."""

from __future__ import annotations

import gc
import threading
import time
import weakref
from types import SimpleNamespace

import pytest

from gsub.commands.command import CommandManager
from gsub.commands.translation_commands import TranslateEntriesCommand
from gsub.models import ASSStyle, SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
from gsub.resources import register_resources
from gsub.translation.models import (
    AuthError,
    CueStatus,
    LANGUAGES,
    PROVIDER_ORDER,
    SOURCE_LANGUAGES,
    TranslationCancelledError,
    TranslationError,
    TranslationProgress,
    TranslationRunResult,
    TranslationSettings,
)
from gsub.translation.secrets import PROVIDER_ENV_VARS, SecretStore
from gsub.translation.service import TranslationService, TranslationSession

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, GLib, Gtk

    register_resources()
    if Gtk.init_check() and Gdk.Display.get_default() is not None:
        Adw.init()
    HAS_DISPLAY = Gdk.Display.get_default() is not None
except Exception:  # pragma: no cover - headless environment without GTK
    HAS_DISPLAY = False

from gsub.widgets.translation_panel import (
    TranslationPanel,
    _format_cue_snippet,
    compute_target_indices,
)

_NEEDS_DISPLAY = pytest.mark.skipif(
    not HAS_DISPLAY,
    reason="no display available for GTK widget tests",
)


def _cue(text: str, start_ms: int = 1000, end_ms: int = 3000, *, style: str = "Default", is_comment: bool = False):
    return SubtitleEntry(
        index=1,
        start_time=TimeCode.from_milliseconds(start_ms),
        end_time=TimeCode.from_milliseconds(end_ms),
        text=text,
        style=style,
        is_comment=is_comment,
    )


def _doc(*entries, fmt: SubtitleFormat = SubtitleFormat.SRT, styles=None) -> SubtitleDocument:
    doc = SubtitleDocument(format=fmt, entries=list(entries))
    if styles is not None:
        doc.styles = list(styles)
    elif fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA):
        doc.styles = [ASSStyle(name="Default", encoding=1)]
    doc.reindex()
    return doc


def _wait_until(predicate, timeout: float = 5.0) -> None:
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while ctx.pending():
            ctx.iteration(False)
        if predicate():
            return
        time.sleep(0.01)
    while ctx.pending():
        ctx.iteration(False)
    assert predicate(), "Timed out waiting for GLib condition"


def _list_children(listbox) -> list:
    items = []
    child = listbox.get_first_child()
    while child is not None:
        items.append(child)
        child = child.get_next_sibling()
    return items


@pytest.fixture
def clean_secret_store(tmp_path, monkeypatch):
    """Isolated SecretStore with no keyring and cleared provider env vars."""
    for env_var in PROVIDER_ENV_VARS.values():
        monkeypatch.delenv(env_var, raising=False)
    return SecretStore(config_dir=str(tmp_path), enable_keyring=False)


@pytest.fixture
def panel_factory(clean_secret_store):
    windows = []

    def make(
        document=None,
        session=None,
        settings=None,
        *,
        secret_store=None,
        service=None,
        apply_to_document: bool = True,
        **callbacks,
    ):
        if document is None:
            document = _doc(
                _cue("Hello world", 1000, 3000),
                _cue("How are you?", 4000, 6000),
                _cue("Goodbye", 7000, 9000),
            )
        if session is None:
            session = TranslationSession()
        if settings is None:
            settings = TranslationSettings()

        window = Gtk.Window()
        windows.append(window)

        recorder = {
            "selected": [],
            "selection_changed": [],
            "applied": [],
            "reverted": [],
            "settings": [],
            "prefs_opened": 0,
            "exported": 0,
            "load_ref": 0,
            "clear_ref": 0,
            "before_action": 0,
            "session_changed": 0,
            "busy": [],
            "closed_cb": 0,
            "closed_signal": 0,
            "commands": CommandManager(),
        }

        def default_apply(translations, rtl_style_names, description):
            recorder["applied"].append(
                (dict(translations), list(rtl_style_names), description)
            )
            if apply_to_document and document is not None:
                cmd = TranslateEntriesCommand(
                    document,
                    translations,
                    rtl_style_names=rtl_style_names,
                    description=description,
                )
                recorder["commands"].execute(cmd)

        panel = TranslationPanel(
            window,
            document,
            session,
            settings,
            secret_store=secret_store or clean_secret_store,
            service=service,
            on_select=callbacks.get("on_select", recorder["selected"].append),
            on_selection_changed=callbacks.get(
                "on_selection_changed",
                lambda indices: recorder["selection_changed"].append(list(indices)),
            ),
            on_apply_translations=callbacks.get("on_apply_translations", default_apply),
            on_revert_cue=callbacks.get("on_revert_cue", recorder["reverted"].append),
            on_settings_changed=callbacks.get("on_settings_changed", recorder["settings"].append),
            on_open_preferences=callbacks.get(
                "on_open_preferences",
                lambda: recorder.__setitem__("prefs_opened", recorder["prefs_opened"] + 1),
            ),
            on_export_translated=callbacks.get(
                "on_export_translated",
                lambda: recorder.__setitem__("exported", recorder["exported"] + 1),
            ),
            on_load_reference=callbacks.get(
                "on_load_reference",
                lambda: recorder.__setitem__("load_ref", recorder["load_ref"] + 1),
            ),
            on_clear_reference=callbacks.get(
                "on_clear_reference",
                lambda: recorder.__setitem__("clear_ref", recorder["clear_ref"] + 1),
            ),
            on_before_action=callbacks.get(
                "on_before_action",
                lambda: recorder.__setitem__("before_action", recorder["before_action"] + 1),
            ),
            on_session_changed=callbacks.get(
                "on_session_changed",
                lambda: recorder.__setitem__("session_changed", recorder["session_changed"] + 1),
            ),
            on_busy_changed=callbacks.get("on_busy_changed", recorder["busy"].append),
            on_close=callbacks.get(
                "on_close",
                lambda: recorder.__setitem__("closed_cb", recorder["closed_cb"] + 1),
            ),
        )
        panel.connect(
            "closed",
            lambda _p: recorder.__setitem__("closed_signal", recorder["closed_signal"] + 1),
        )
        window.set_child(panel)
        return panel, recorder

    yield make
    for win in windows:
        win.destroy()


# ---------------------------------------------------------------------------
# Pure-Python Unit Tests (no display required)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestComputeTargetIndices:
    def test_all_four_scopes(self):
        doc = _doc(
            _cue("Zero"),
            _cue("One"),
            _cue("Two"),
            _cue("Three"),
            _cue("Four"),
        )
        session = TranslationSession()
        session.snapshot_document(doc)
        session.mark_translated(doc.entries[0])
        session.mark_edited(doc.entries[1])
        session.mark_failed(doc.entries[2], "Timeout")
        session.mark_skipped(doc.entries[3], "Comment line")
        # index 4 remains UNTRANSLATED

        assert compute_target_indices(doc, session, "all", [1, 3]) == [0, 1, 2, 3, 4]
        assert compute_target_indices(doc, session, "selected", [3, 1, 1, -1, 99]) == [1, 3]
        assert compute_target_indices(doc, session, "selected", []) == []
        assert compute_target_indices(doc, session, "untranslated", [0, 1]) == [4]
        assert compute_target_indices(doc, session, "failed", [0, 1]) == [2]

    def test_edge_cases_none_doc_and_none_session(self):
        assert compute_target_indices(None, None, "all", [0]) == []
        empty_doc = _doc()
        assert compute_target_indices(empty_doc, None, "all", [0]) == []

        doc = _doc(_cue("A"), _cue("B"))
        assert compute_target_indices(doc, None, "untranslated", None) == [0, 1]
        assert compute_target_indices(doc, None, "failed", None) == []
        assert compute_target_indices(doc, None, "selected", None) == []


@pytest.mark.unit
class TestFormatCueSnippet:
    def test_strips_ass_override_blocks_and_converts_breaks(self):
        raw = r"{\an8\i1}First line\N{\b1}Second\nThird\hline{\b0}"
        assert _format_cue_snippet(raw, SubtitleFormat.ASS) == "First line Second Third line"
        assert _format_cue_snippet(raw, SubtitleFormat.SSA) == "First line Second Third line"

    def test_srt_collapses_newlines_and_keeps_literal_braces(self):
        raw = "{note} First\nSecond\r\nThird"
        assert _format_cue_snippet(raw, SubtitleFormat.SRT) == "{note} First Second Third"

    def test_truncates_overlong_text(self):
        long_text = "word " * 100
        snippet = _format_cue_snippet(long_text, SubtitleFormat.SRT, max_chars=40)
        assert len(snippet) <= 40
        assert snippet.endswith("…")


# ---------------------------------------------------------------------------
# GTK Widget & Async Integration Tests
# ---------------------------------------------------------------------------


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestTranslationPanelControls:
    def test_panel_creation_and_initial_state(self, panel_factory):
        panel, recorder = panel_factory()

        assert panel.is_running is False
        assert panel.get_visible() is True
        assert panel.selected_scope == "all"
        assert panel.provider_dropdown.get_model().get_n_items() == len(PROVIDER_ORDER)
        assert panel.source_lang_dropdown.get_model().get_n_items() == len(SOURCE_LANGUAGES)
        assert panel.target_lang_dropdown.get_model().get_n_items() == len(LANGUAGES)
        assert panel.translate_button.get_label() == "Translate"
        assert panel.translate_button.has_css_class("suggested-action")
        assert not panel.translate_button.has_css_class("destructive-action")
        assert panel.retry_failed_button.get_visible() is False
        assert panel.api_key_notice.get_visible() is False
        assert panel.formality_row.get_visible() is False
        assert panel.clear_reference_button.get_sensitive() is False
        assert panel.summary_label.get_text() == "3 untranslated"
        assert panel.selection_bar.get_visible() is True
        assert panel.selection_count_label.get_text() == "Select lines to translate"
        assert panel.select_all_button.get_sensitive() is True
        assert panel.select_none_button.get_sensitive() is False
        assert panel.get_selected_indices() == []
        cue_rows = _list_children(panel.cue_list_box)
        assert len(cue_rows) == 3
        assert all(
            row.translate_button.get_icon_name() == "gsub-translate-symbolic"
            for row in cue_rows
        )
        assert recorder["settings"] == []
        assert recorder["selection_changed"] == []

        # Preferences button triggers callback
        panel.preferences_button.emit("clicked")
        assert recorder["prefs_opened"] == 1

    def test_set_settings_syncs_widgets_without_feedback_loop(self, panel_factory):
        panel, recorder = panel_factory()

        updated = TranslationSettings(
            provider="deepl",
            source_language="fr",
            target_language="ar",
            deepl_formality="more",
            custom_instructions="Keep dialogue casual",
            glossary="Hero = بطل",
            skip_comments=False,
            apply_rtl_polish=False,
            batch_size=35,
            timeout_seconds=90,
        )
        panel.set_settings(updated)

        assert recorder["settings"] == []
        assert panel.provider_dropdown.get_selected() == PROVIDER_ORDER.index("deepl")
        assert panel.formality_row.get_visible() is True
        assert panel.swap_languages_button.get_sensitive() is True
        assert panel.skip_comments_check.get_active() is False
        assert panel.rtl_polish_check.get_active() is False
        assert panel._textview_text(panel.instructions_textview) == "Keep dialogue casual"
        assert panel._textview_text(panel.glossary_textview) == "Hero = بطل"

        # Interactive edit emits updated settings AND preserves non-panel fields
        panel.skip_comments_check.set_active(True)
        assert len(recorder["settings"]) == 1
        emitted = recorder["settings"][-1]
        assert emitted.skip_comments is True
        assert emitted.batch_size == 35
        assert emitted.timeout_seconds == 90
        assert emitted.provider == "deepl"

    def test_language_swap_and_auto_disable(self, panel_factory):
        panel, recorder = panel_factory(
            settings=TranslationSettings(source_language="auto", target_language="ar")
        )
        assert panel.swap_languages_button.get_sensitive() is False

        # Clicking while source is auto does nothing
        panel.swap_languages_button.emit("clicked")
        assert panel.settings.source_language == "auto"
        assert panel.settings.target_language == "ar"

        # Choose explicit source language -> swap becomes enabled
        en_idx = [code for code, _ in SOURCE_LANGUAGES].index("en")
        panel.source_lang_dropdown.set_selected(en_idx)
        assert panel.settings.source_language == "en"
        assert panel.swap_languages_button.get_sensitive() is True

        recorder["settings"].clear()
        panel.swap_languages_button.emit("clicked")
        assert panel.settings.source_language == "ar"
        assert panel.settings.target_language == "en"
        assert len(recorder["settings"]) == 1
        assert recorder["settings"][-1].source_language == "ar"
        assert recorder["settings"][-1].target_language == "en"

    def test_provider_switch_api_key_notice_and_deepl_formality(
        self, panel_factory, clean_secret_store
    ):
        panel, recorder = panel_factory(secret_store=clean_secret_store)

        # Default google_free needs no key and hides formality
        assert panel.api_key_notice.get_visible() is False
        assert panel.formality_row.get_visible() is False

        # Switch to openai_compat (default preset "openai" requires key)
        panel.provider_dropdown.set_selected(PROVIDER_ORDER.index("openai_compat"))
        assert panel.api_key_notice.get_visible() is True
        assert "OpenAI-Compatible" in panel.api_key_notice_label.get_text()
        assert panel.formality_row.get_visible() is False

        # Clicking Configure Key… invokes on_open_preferences
        panel.configure_key_button.emit("clicked")
        assert recorder["prefs_opened"] == 1

        # Store key and refresh -> banner hides
        clean_secret_store.set_api_key("openai_compat", "sk-test-123")
        panel.refresh()
        assert panel.api_key_notice.get_visible() is False

        # Switch to DeepL without key -> banner AND formality row both visible
        panel.provider_dropdown.set_selected(PROVIDER_ORDER.index("deepl"))
        assert panel.api_key_notice.get_visible() is True
        assert panel.formality_row.get_visible() is True

        # Switch to Gemini without key -> banner visible, formality hidden
        panel.provider_dropdown.set_selected(PROVIDER_ORDER.index("gemini"))
        assert panel.api_key_notice.get_visible() is True
        assert panel.formality_row.get_visible() is False

        # Switch to LibreTranslate -> no key required, banner hidden
        panel.provider_dropdown.set_selected(PROVIDER_ORDER.index("libretranslate"))
        assert panel.api_key_notice.get_visible() is False
        assert panel.formality_row.get_visible() is False

        # OpenAI-compatible with Ollama preset needs no key
        panel.set_settings(
            TranslationSettings(provider="openai_compat", openai_preset="ollama")
        )
        assert panel.api_key_notice.get_visible() is False

    def test_options_expander_controls_emit_settings_updates(self, panel_factory):
        panel, recorder = panel_factory(
            settings=TranslationSettings(provider="deepl")
        )

        panel.instructions_textview.get_buffer().set_text("Formal documentary tone")
        panel.flush_pending_settings()
        assert panel.settings.custom_instructions == "Formal documentary tone"
        assert recorder["settings"][-1].custom_instructions == "Formal documentary tone"

        panel.glossary_textview.get_buffer().set_text("Gsub = جيسب")
        panel.flush_pending_settings()
        assert panel.settings.glossary == "Gsub = جيسب"
        assert recorder["settings"][-1].glossary == "Gsub = جيسب"

        # Select "more" formality (index 1)
        panel.formality_dropdown.set_selected(1)
        assert panel.settings.deepl_formality == "more"
        assert recorder["settings"][-1].deepl_formality == "more"

        panel.rtl_polish_check.set_active(False)
        assert panel.settings.apply_rtl_polish is False
        assert recorder["settings"][-1].apply_rtl_polish is False


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestTranslationPanelExecution:
    def test_async_translation_single_undo_batch_and_rtl_styles(self, panel_factory):
        doc = _doc(
            _cue(r"{\an8}Hello world", 1000, 3000, style="Default"),
            _cue("How are you?", 4000, 6000, style="Default"),
            _cue("Comment cue", 7000, 9000, style="Default", is_comment=True),
            fmt=SubtitleFormat.ASS,
            styles=[ASSStyle(name="Default", encoding=1)],
        )
        session = TranslationSession()
        seen_threads = []

        class MockService:
            def translate_document(
                self,
                document,
                settings,
                *,
                indices=None,
                secret_store=None,
                api_key=None,
                cancel_event=None,
                on_batch_done=None,
                on_progress=None,
            ):
                seen_threads.append(threading.current_thread().name)
                assert indices == [0, 1, 2]
                if on_progress:
                    on_progress(
                        TranslationProgress(
                            completed=0,
                            total=2,
                            failed=0,
                            skipped=1,
                            current_batch=1,
                            total_batches=2,
                            message="Translating batch 1 of 2…",
                        )
                    )
                if on_batch_done:
                    on_batch_done({0: r"{\an8}مرحبا بالعالم"}, {})
                    on_batch_done({}, {1: "HTTP 429: Rate limit"})
                if on_progress:
                    on_progress(
                        TranslationProgress(
                            completed=1,
                            total=2,
                            failed=1,
                            skipped=1,
                            current_batch=2,
                            total_batches=2,
                            message="Completed batch 2 of 2.",
                        )
                    )
                return TranslationRunResult(
                    translations={0: r"{\an8}مرحبا بالعالم"},
                    errors={1: "HTTP 429: Rate limit"},
                    skipped={2: "Comment line"},
                    cancelled=False,
                    rtl_style_names=["Default"],
                )

        panel, recorder = panel_factory(
            document=doc,
            session=session,
            settings=TranslationSettings(target_language="ar"),
            service=MockService(),
        )

        started = panel.start_translation()
        assert started is True
        assert panel.is_running is True
        assert panel.translate_button.get_label() == "Cancel"
        assert panel.translate_button.has_css_class("destructive-action")
        assert recorder["before_action"] == 1
        assert recorder["busy"] == [True]

        _wait_until(lambda: not panel.is_running)

        # Ran on a background worker thread, not the main thread
        assert len(seen_threads) == 1
        assert seen_threads[0] != threading.main_thread().name

        # Applied in ONE single undoable batch with rtl_style_names
        assert len(recorder["applied"]) == 1
        translations, rtl_styles, description = recorder["applied"][0]
        assert translations == {0: r"{\an8}مرحبا بالعالم"}
        assert rtl_styles == ["Default"]
        assert "Arabic" in description

        # Document and ASS RTL encoding mutated and undoable in one step
        assert doc.entries[0].text == r"{\an8}مرحبا بالعالم"
        assert doc.styles[0].encoding == -1
        assert recorder["commands"].can_undo()
        recorder["commands"].undo()
        assert doc.entries[0].text == r"{\an8}Hello world"
        assert doc.styles[0].encoding == 1
        recorder["commands"].redo()
        assert doc.entries[0].text == r"{\an8}مرحبا بالعالم"

        # Session statuses updated properly
        assert session.is_active is True
        assert session.get_status(doc.entries[0]) == CueStatus.TRANSLATED
        assert session.get_status(doc.entries[1]) == CueStatus.FAILED
        assert session.get_error(doc.entries[1]) == "HTTP 429: Rate limit"
        assert session.get_status(doc.entries[2]) == CueStatus.SKIPPED

        # UI restored cleanly + Retry Failed visible
        assert panel.translate_button.get_label() == "Translate"
        assert panel.translate_button.has_css_class("suggested-action")
        assert panel.retry_failed_button.get_visible() is True
        assert panel.retry_failed_button.get_sensitive() is True
        assert panel.clear_reference_button.get_sensitive() is True
        assert recorder["busy"] == [True, False]
        assert recorder["session_changed"] >= 1
        assert "1 translated" in panel.summary_label.get_text()
        assert "1 failed" in panel.summary_label.get_text()
        assert "1 skipped" in panel.summary_label.get_text()

        # Rows reflect ASS snippet stripping, current snippet, BiDi direction, and error caption
        cue_rows = _list_children(panel.cue_list_box)
        assert cue_rows[0].original_label.get_text() == "Hello world"
        assert cue_rows[0].original_label.get_direction() == Gtk.TextDirection.LTR
        assert cue_rows[0].current_label.get_text() == "مرحبا بالعالم"
        assert cue_rows[0].current_label.get_direction() == Gtk.TextDirection.RTL
        assert cue_rows[0].status_pill.has_css_class("translated")
        assert cue_rows[1].status_pill.has_css_class("failed")
        assert cue_rows[1].error_label.get_text() == "HTTP 429: Rate limit"
        assert cue_rows[2].status_pill.has_css_class("skipped")

    def test_cancellation_preserves_partial_translations(self, panel_factory):
        doc = _doc(_cue("One"), _cue("Two"), _cue("Three"), _cue("Four"))
        session = TranslationSession()
        batch1_done = threading.Event()

        class CancellableService:
            def translate_document(
                self,
                document,
                settings,
                *,
                indices=None,
                secret_store=None,
                api_key=None,
                cancel_event=None,
                on_batch_done=None,
                on_progress=None,
            ):
                partial = {0: "Uno", 1: "Dos"}
                if on_batch_done:
                    on_batch_done(partial, {})
                batch1_done.set()
                # Wait until panel requests cancel
                assert cancel_event.wait(timeout=3.0)
                return TranslationRunResult(
                    translations=partial,
                    cancelled=True,
                )

        panel, recorder = panel_factory(
            document=doc,
            session=session,
            settings=TranslationSettings(target_language="es"),
            service=CancellableService(),
        )

        panel.start_translation()
        assert batch1_done.wait(timeout=3.0)
        panel.translate_button.emit("clicked")  # Click "Cancel"

        _wait_until(lambda: not panel.is_running)

        assert len(recorder["applied"]) == 1
        translations, _rtl, _desc = recorder["applied"][0]
        assert translations == {0: "Uno", 1: "Dos"}
        assert doc.entries[0].text == "Uno"
        assert doc.entries[1].text == "Dos"
        assert doc.entries[2].text == "Three"
        assert session.get_status(doc.entries[0]) == CueStatus.TRANSLATED
        assert session.get_status(doc.entries[2]) == CueStatus.UNTRANSLATED
        assert "Cancelled" in panel.progress_label.get_text()
        assert "2" in panel.progress_label.get_text()

    def test_cancellation_exception_preserves_accumulated_batches(self, panel_factory):
        doc = _doc(_cue("One"), _cue("Two"))
        session = TranslationSession()

        class RaisingCancelService:
            def translate_document(
                self,
                document,
                settings,
                *,
                indices=None,
                secret_store=None,
                api_key=None,
                cancel_event=None,
                on_batch_done=None,
                on_progress=None,
            ):
                if on_batch_done:
                    on_batch_done({0: "Eins"}, {})
                raise TranslationCancelledError("Cancelled mid-batch")

        panel, recorder = panel_factory(
            document=doc,
            session=session,
            settings=TranslationSettings(target_language="de"),
            service=RaisingCancelService(),
        )

        panel.start_translation()
        _wait_until(lambda: not panel.is_running)

        assert len(recorder["applied"]) == 1
        assert recorder["applied"][0][0] == {0: "Eins"}
        assert session.get_status(doc.entries[0]) == CueStatus.TRANSLATED
        assert "Cancelled" in panel.progress_label.get_text()

    def test_translate_single_cue_and_retry_failed(self, panel_factory):
        doc = _doc(_cue("First"), _cue("Second"), _cue("Third"))
        session = TranslationSession()
        seen_indices = []

        class SingleCueService:
            def translate_document(
                self,
                document,
                settings,
                *,
                indices=None,
                secret_store=None,
                api_key=None,
                cancel_event=None,
                on_batch_done=None,
                on_progress=None,
            ):
                seen_indices.append(list(indices))
                translations = {idx: f"TR:{document.entries[idx].text}" for idx in indices}
                if on_batch_done:
                    on_batch_done(translations, {})
                return TranslationRunResult(translations=translations)

        panel, recorder = panel_factory(
            document=doc,
            session=session,
            settings=TranslationSettings(target_language="fr"),
            service=SingleCueService(),
        )

        # Translate single cue #2 (index 1)
        assert panel.translate_single_cue(1) is True
        _wait_until(lambda: not panel.is_running)

        assert seen_indices == [[1]]
        assert len(recorder["applied"]) == 1
        translations, _rtl, desc = recorder["applied"][0]
        assert translations == {1: "TR:Second"}
        assert "#2" in desc
        assert doc.entries[1].text == "TR:Second"
        assert session.get_status(doc.entries[1]) == CueStatus.TRANSLATED

        # Mark index 2 as failed -> Retry Failed targets only index 2
        session.mark_failed(doc.entries[2], "Network hiccup")
        panel.refresh()
        assert panel.retry_failed_button.get_visible() is True
        panel.retry_failed_button.emit("clicked")
        _wait_until(lambda: not panel.is_running)

        assert seen_indices[-1] == [2]
        assert doc.entries[2].text == "TR:Third"
        assert session.get_status(doc.entries[2]) == CueStatus.TRANSLATED
        assert panel.retry_failed_button.get_visible() is False

    def test_auth_error_shows_message_and_resets_busy(self, panel_factory):
        class FailingAuthService:
            def translate_document(self, *args, **kwargs):
                raise AuthError("API key is required for DeepL.")

        panel, recorder = panel_factory(
            settings=TranslationSettings(provider="deepl"),
            service=FailingAuthService(),
        )

        panel.start_translation()
        _wait_until(lambda: not panel.is_running)

        assert recorder["applied"] == []
        assert recorder["busy"] == [True, False]
        assert "API key is required for DeepL." in panel.progress_label.get_text()
        assert panel.progress_box.get_visible() is True

    def test_selected_scope_empty_scope_and_per_cue_translate_button(self, panel_factory):
        doc = _doc(_cue("A"), _cue("B"), _cue("C"))
        seen_indices = []

        class RecordingService:
            def translate_document(self, document, settings, *, indices=None, **_kwargs):
                seen_indices.append(list(indices))
                return TranslationRunResult(
                    translations={i: f"T:{document.entries[i].text}" for i in indices}
                )

        panel, recorder = panel_factory(document=doc, service=RecordingService())

        # Switch scope to "selected" (index 1) with empty selection -> no worker launched
        panel.scope_dropdown.set_selected(1)
        assert panel.selected_scope == "selected"
        assert panel.start_translation() is False
        assert panel.is_running is False
        assert recorder["busy"] == []
        assert "No subtitles match" in panel.progress_label.get_text()

        # Select indices [0, 2] -> worker receives [0, 2]
        panel.set_selected_indices([2, 0])
        assert panel.start_translation() is True
        _wait_until(lambda: not panel.is_running)
        assert seen_indices == [[0, 2]]
        assert doc.entries[0].text == "T:A"
        assert doc.entries[1].text == "B"
        assert doc.entries[2].text == "T:C"

        # Clicking row 1's per-cue translate button translates only index 1
        cue_rows = _list_children(panel.cue_list_box)
        cue_rows[1].translate_button.emit("clicked")
        _wait_until(lambda: not panel.is_running)
        assert seen_indices == [[0, 2], [1]]
        assert doc.entries[1].text == "T:B"

    def test_real_translation_service_end_to_end(self, panel_factory, clean_secret_store, monkeypatch):
        """Verify TranslationPanel integrates cleanly with the real TranslationService."""
        from gsub.translation.providers import GoogleFreeProvider

        def fake_translate_batch(self, cues, settings, api_key="", *, cancel_event=None):
            return {cue.index: f"AR:{cue.text}" for cue in cues}

        monkeypatch.setattr(GoogleFreeProvider, "translate_batch", fake_translate_batch)

        doc = _doc(
            _cue(r"{\i1}Hello{\i0}", 1000, 3000),
            _cue("Comment", 4000, 6000, is_comment=True),
            fmt=SubtitleFormat.ASS,
        )
        session = TranslationSession()
        service = TranslationService(secret_store=clean_secret_store)
        panel, recorder = panel_factory(
            document=doc,
            session=session,
            settings=TranslationSettings(provider="google_free", target_language="fr"),
            secret_store=clean_secret_store,
            service=service,
        )

        assert panel.start_translation() is True
        _wait_until(lambda: not panel.is_running)

        assert len(recorder["applied"]) == 1
        assert doc.entries[0].text == r"{\i1}AR:Hello{\i0}"
        assert session.get_status(doc.entries[0]) == CueStatus.TRANSLATED
        assert session.get_status(doc.entries[1]) == CueStatus.SKIPPED

    def test_mid_run_error_preserves_partial_and_ass_rtl_styles(self, panel_factory):
        doc = _doc(
            _cue(r"Hello {\b1}world{\b0}", 1000, 3000, style="Default"),
            _cue("Second", 4000, 6000, style="Default"),
            fmt=SubtitleFormat.ASS,
            styles=[ASSStyle(name="Default", encoding=1)],
        )

        class PartialErrorService:
            def translate_document(self, document, settings, *, on_batch_done=None, **_kwargs):
                if on_batch_done:
                    on_batch_done({0: r"مرحبا {\b1}بالعالم{\b0}"}, {})
                raise TranslationError("Upstream timeout on batch 2")

        panel, recorder = panel_factory(
            document=doc,
            settings=TranslationSettings(target_language="ar", apply_rtl_polish=True),
            service=PartialErrorService(),
        )

        panel.start_translation()
        _wait_until(lambda: not panel.is_running)

        assert len(recorder["applied"]) == 1
        translations, rtl_styles, _desc = recorder["applied"][0]
        assert translations == {0: r"مرحبا {\b1}بالعالم{\b0}"}
        assert rtl_styles == ["Default"]
        assert doc.styles[0].encoding == -1
        assert "Upstream timeout on batch 2" in panel.progress_label.get_text()

    def test_reentrant_refresh_during_apply_and_set_document_mid_run(self, panel_factory):
        doc1 = _doc(_cue("Doc 1"))
        session1 = TranslationSession()
        started = threading.Event()
        release = threading.Event()

        class SlowService:
            def translate_document(self, document, settings, *, cancel_event=None, **_kwargs):
                started.set()
                release.wait(timeout=3.0)
                return TranslationRunResult(translations={0: "Stale result"})

        panel_holder = []

        def apply_with_reentrant_refresh(translations, rtl_styles, desc):
            if panel_holder:
                panel_holder[0].refresh()

        panel, recorder = panel_factory(
            document=doc1,
            session=session1,
            service=SlowService(),
            on_apply_translations=apply_with_reentrant_refresh,
        )
        panel_holder.append(panel)

        panel.start_translation()
        assert started.wait(timeout=3.0)

        # Switching documents mid-run cancels old worker and isolates new document
        doc2 = _doc(_cue("Fresh Doc 2"))
        session2 = TranslationSession()
        panel.set_document(doc2, session2)
        assert panel.is_running is False
        assert recorder["busy"] == [True, False]

        # Let old worker finish and flush GLib idle callbacks -> doc2 stays untouched
        release.set()
        time.sleep(0.05)
        _wait_until(lambda: True)
        assert doc2.entries[0].text == "Fresh Doc 2"
        assert session2.get_status(doc2.entries[0]) == CueStatus.UNTRANSLATED


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestTranslationPanelReviewAndLifecycle:
    def test_per_cue_revert_callback_and_row_selection(self, panel_factory):
        doc = _doc(_cue("Original 1"), _cue("Original 2"))
        session = TranslationSession()
        session.snapshot_document(doc)
        doc.entries[0].text = "Translated 1"
        session.mark_translated(doc.entries[0])

        panel, recorder = panel_factory(document=doc, session=session)
        cue_rows = _list_children(panel.cue_list_box)

        # Row 0 is translated -> revert visible; row 1 untranslated & same -> revert hidden
        assert cue_rows[0].revert_button.get_visible() is True
        assert cue_rows[0].revert_button.get_sensitive() is True
        assert cue_rows[1].revert_button.get_visible() is False

        # Click revert on row 0
        cue_rows[0].revert_button.emit("clicked")
        assert recorder["before_action"] == 1
        assert recorder["reverted"] == [0]

        # Activate row 1 -> flushes pending editor changes then selects index 1
        panel.cue_list_box.emit("row-activated", cue_rows[1])
        assert recorder["before_action"] == 2
        assert recorder["selected"] == [1]
        assert cue_rows[1].has_css_class("accent")

    def test_cue_filtering_navigation_and_pagination(self, panel_factory):
        total = 215
        entries = [_cue(f"Line {i}", i * 2000, i * 2000 + 1500) for i in range(total)]
        doc = _doc(*entries)
        session = TranslationSession()
        session.snapshot_document(doc)
        doc.entries[2].text = "Traduit 2"
        session.mark_translated(doc.entries[2])
        doc.entries[5].text = "Edited 5"
        session.mark_edited(doc.entries[5])
        session.mark_failed(doc.entries[10], "Bad gateway")
        session.mark_skipped(doc.entries[15], "Comment line")

        panel, recorder = panel_factory(document=doc, session=session)

        # Pagination caps initial rows at RENDER_LIMIT (200) + "Show more" row
        initial_children = _list_children(panel.cue_list_box)
        assert len(initial_children) == TranslationPanel.RENDER_LIMIT + 1
        assert "15 remaining" in initial_children[-1].get_title()

        # Expanding "Show more" appends remaining 15 rows and removes pager row
        initial_children[-1].emit("activated")
        expanded_children = _list_children(panel.cue_list_box)
        assert len(expanded_children) == total

        # Filter to Translated (index 2 in _FILTERS)
        panel.filter_dropdown.set_selected(2)
        rows_tr = _list_children(panel.cue_list_box)
        assert [r.cue_index for r in rows_tr] == [2]

        # Filter to Edited (index 3)
        panel.filter_dropdown.set_selected(3)
        assert [r.cue_index for r in _list_children(panel.cue_list_box)] == [5]

        # Filter to Failed (index 4)
        panel.filter_dropdown.set_selected(4)
        assert [r.cue_index for r in _list_children(panel.cue_list_box)] == [10]

        # Filter to Skipped (index 5)
        panel.filter_dropdown.set_selected(5)
        assert [r.cue_index for r in _list_children(panel.cue_list_box)] == [15]

        # Prev/Next navigation wraps cleanly on All filter
        panel.filter_dropdown.set_selected(0)
        panel.set_selected_indices([0])
        panel.previous_button.emit("clicked")
        assert recorder["selected"][-1] == total - 1
        panel.next_button.emit("clicked")
        assert recorder["selected"][-1] == 0

    def test_reference_export_buttons_and_set_document(self, panel_factory):
        doc1 = _doc(_cue("Doc 1"))
        session1 = TranslationSession()
        session1.snapshot_document(doc1)

        panel, recorder = panel_factory(document=doc1, session=session1)
        # Untouched snapshot keeps Clear Ref disabled until meaningful data exists.
        assert panel.clear_reference_button.get_sensitive() is False

        session1.mark_translated(doc1.entries[0])
        panel.refresh()
        assert panel.clear_reference_button.get_sensitive() is True

        panel.load_reference_button.emit("clicked")
        panel.export_button.emit("clicked")
        panel.clear_reference_button.emit("clicked")
        assert recorder["load_ref"] == 1
        assert recorder["exported"] == 1
        assert recorder["clear_ref"] == 1
        assert recorder["before_action"] == 3

        # External reference file also enables Clear Ref even before translating.
        ref_doc = _doc(_cue("External ref 1"))
        session_ext = TranslationSession()
        session_ext.load_external_reference(doc1, ref_doc, "/tmp/ref.srt")
        panel.set_document(doc1, session_ext)
        assert panel.clear_reference_button.get_sensitive() is True

        # Switch to a fresh document & inactive session
        doc2 = _doc(_cue("Doc 2 A"), _cue("Doc 2 B"))
        session2 = TranslationSession()
        panel.set_document(doc2, session2)
        assert panel.document is doc2
        assert panel.session is session2
        assert panel.clear_reference_button.get_sensitive() is False
        assert len(_list_children(panel.cue_list_box)) == 2
        assert panel.summary_label.get_text() == "2 untranslated"

    def test_close_emits_signal_and_cancels_running_job(self, panel_factory):
        started_evt = threading.Event()
        cancel_seen = threading.Event()

        class BlockingService:
            def translate_document(
                self,
                document,
                settings,
                *,
                indices=None,
                secret_store=None,
                api_key=None,
                cancel_event=None,
                on_batch_done=None,
                on_progress=None,
            ):
                started_evt.set()
                if cancel_event.wait(timeout=3.0):
                    cancel_seen.set()
                return TranslationRunResult(cancelled=True)

        panel, recorder = panel_factory(service=BlockingService())
        panel.start_translation()
        assert started_evt.wait(timeout=3.0)

        panel.close()
        assert panel.get_visible() is False
        assert recorder["closed_cb"] == 1
        assert recorder["closed_signal"] == 1
        assert cancel_seen.wait(timeout=3.0)

        _wait_until(lambda: not panel.is_running)
        assert recorder["busy"] == [True, False]

    def test_mid_run_structural_edits_use_snapshot_and_remap_by_entry_identity(
        self, panel_factory
    ):
        e0 = _cue("First", 1000, 2000)
        e1 = _cue("Second", 3000, 4000)
        e2 = _cue("Third", 5000, 6000)
        doc = _doc(e0, e1, e2)
        session = TranslationSession()
        started = threading.Event()
        release = threading.Event()
        seen_texts: list[str] = []

        class SlowSnapshotService:
            def translate_document(self, document, settings, *, indices=None, **_kwargs):
                started.set()
                release.wait(timeout=3.0)
                # Must read the isolated snapshot even though live doc.entries changed.
                seen_texts.extend(entry.text for entry in document.entries)
                return TranslationRunResult(
                    translations={
                        i: f"T:{document.entries[i].text}" for i in (indices or [])
                    }
                )

        panel, recorder = panel_factory(
            document=doc,
            session=session,
            service=SlowSnapshotService(),
        )
        assert panel.start_translation() is True
        assert started.wait(timeout=2.0)

        # Mutate live document.entries mid-run: delete e0 and prepend a brand-new cue.
        inserted = _cue("Inserted", 0, 500)
        doc.entries.pop(0)  # removes e0
        doc.entries.insert(0, inserted)  # [inserted, e1, e2]
        doc.reindex()

        release.set()
        _wait_until(lambda: not panel.is_running)

        # Worker saw the original 3-cue snapshot without crashing.
        assert seen_texts == ["First", "Second", "Third"]
        # Inserted cue untouched; deleted e0 skipped; e1 & e2 remapped to indices 1 & 2.
        assert doc.entries[0] is inserted
        assert doc.entries[0].text == "Inserted"
        assert doc.entries[1] is e1
        assert doc.entries[1].text == "T:Second"
        assert doc.entries[2] is e2
        assert doc.entries[2].text == "T:Third"
        assert session.get_status(e1) == CueStatus.TRANSLATED
        assert session.get_status(e2) == CueStatus.TRANSLATED


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestTranslationPanelMultiSelection:
    @staticmethod
    def _simulate_shift_toggle(panel: TranslationPanel, row) -> None:
        """Drive the row checkbox's Capture GestureClick handlers with SHIFT_MASK."""
        fake_gesture = SimpleNamespace(
            get_current_event_state=lambda: Gdk.ModifierType.SHIFT_MASK,
            get_widget=lambda: row.check_button,
        )
        panel._on_row_check_pressed(fake_gesture, 1, 5.0, 5.0, row.cue_index)
        panel._on_row_check_released(fake_gesture, 1, 5.0, 5.0, row.cue_index)
        row.check_button.set_active(not row.check_button.get_active())

    def test_checkbox_toggling_auto_scope_translate_button_and_targeted_run(
        self, panel_factory
    ):
        doc = _doc(
            _cue("Line zero", 1000, 2000),
            _cue("Line one", 3000, 4000),
            _cue("Line two", 5000, 6000),
            _cue("Line three", 7000, 8000),
        )
        seen_indices: list[list[int]] = []

        class RecordingService:
            def translate_document(self, document, settings, *, indices=None, **_kwargs):
                seen_indices.append(list(indices))
                return TranslationRunResult(
                    translations={
                        i: f"TR:{document.entries[i].text}" for i in (indices or [])
                    }
                )

        panel, recorder = panel_factory(document=doc, service=RecordingService())
        cue_rows = _list_children(panel.cue_list_box)

        # Per-cue translate buttons use the custom symbolic translation icon
        assert all(
            row.translate_button.get_icon_name() == "gsub-translate-symbolic"
            for row in cue_rows
        )
        assert panel.selected_scope == "all"
        assert panel.translate_button.get_label() == "Translate"

        # Toggle first row -> auto-switches scope to "selected", updates label & callback
        cue_rows[0].check_button.set_active(True)
        assert panel.get_selected_indices() == [0]
        assert recorder["selection_changed"] == [[0]]
        assert panel.selected_scope == "selected"
        assert panel.selection_count_label.get_text() == "1 selected"
        assert panel.select_none_button.get_sensitive() is True
        assert panel.translate_button.get_label() == "Translate 1 Selected"
        assert panel.translate_button.get_sensitive() is True

        # Toggle a second row -> keeps existing check and updates count/button
        cue_rows[2].check_button.set_active(True)
        assert panel.get_selected_indices() == [0, 2]
        assert recorder["selection_changed"] == [[0], [0, 2]]
        assert panel.selection_count_label.get_text() == "2 selected"
        assert panel.translate_button.get_label() == "Translate 2 Selected"
        assert cue_rows[0].check_button.get_active() is True
        assert cue_rows[1].check_button.get_active() is False
        assert cue_rows[2].check_button.get_active() is True

        # Translating translates ONLY the checked rows [0, 2]
        assert panel.start_translation() is True
        _wait_until(lambda: not panel.is_running)
        assert seen_indices == [[0, 2]]
        assert doc.entries[0].text == "TR:Line zero"
        assert doc.entries[1].text == "Line one"
        assert doc.entries[2].text == "TR:Line two"
        assert doc.entries[3].text == "Line three"
        # After finishing, Translate button restores "Translate 2 Selected"
        assert panel.translate_button.get_label() == "Translate 2 Selected"
        assert panel.translate_button.get_sensitive() is True

        # Unchecking all rows disables Translate Selected with helpful tooltip
        cue_rows = _list_children(panel.cue_list_box)
        cue_rows[0].check_button.set_active(False)
        cue_rows[2].check_button.set_active(False)
        assert panel.get_selected_indices() == []
        assert panel.selection_count_label.get_text() == "Select lines to translate"
        assert panel.select_none_button.get_sensitive() is False
        assert panel.translate_button.get_label() == "Translate Selected"
        assert panel.translate_button.get_sensitive() is False
        assert (
            panel.translate_button.get_tooltip_text()
            == "Select one or more subtitles below to translate"
        )

        # Switching scope back to "all" re-enables Translate with default label
        panel.scope_dropdown.set_selected(0)
        assert panel.selected_scope == "all"
        assert panel.translate_button.get_label() == "Translate"
        assert panel.translate_button.get_sensitive() is True

    def test_shift_click_range_selection_and_filtered_range(self, panel_factory):
        doc = _doc(
            _cue("Zero"),
            _cue("One"),
            _cue("Two"),
            _cue("Three"),
            _cue("Four"),
            _cue("Five"),
        )
        session = TranslationSession()
        session.snapshot_document(doc)
        session.mark_failed(doc.entries[1], "Err 1")
        session.mark_failed(doc.entries[3], "Err 3")
        session.mark_failed(doc.entries[5], "Err 5")

        panel, recorder = panel_factory(document=doc, session=session)
        cue_rows = _list_children(panel.cue_list_box)

        # Verify Capture GestureClick controller is attached to row checkboxes
        assert isinstance(cue_rows[0].check_click_gesture, Gtk.GestureClick)
        assert (
            cue_rows[0].check_click_gesture.get_propagation_phase()
            == Gtk.PropagationPhase.CAPTURE
        )

        # Check row 1, then Shift+Click row 4 -> selects [1, 2, 3, 4]
        cue_rows[1].check_button.set_active(True)
        recorder["selection_changed"].clear()
        self._simulate_shift_toggle(panel, cue_rows[4])

        assert panel.get_selected_indices() == [1, 2, 3, 4]
        assert recorder["selection_changed"] == [[1, 2, 3, 4]]
        assert [r.check_button.get_active() for r in cue_rows] == [
            False,
            True,
            True,
            True,
            True,
            False,
        ]
        assert panel.translate_button.get_label() == "Translate 4 Selected"

        # Shift+Click row 2 (currently checked -> toggles to unchecked) unchecks 2..4
        recorder["selection_changed"].clear()
        self._simulate_shift_toggle(panel, cue_rows[2])
        assert panel.get_selected_indices() == [1]
        assert recorder["selection_changed"] == [[1]]
        assert [r.check_button.get_active() for r in cue_rows] == [
            False,
            True,
            False,
            False,
            False,
            False,
        ]

        # Under Failed filter ([1, 3, 5]), Shift+Click checks ONLY visible filtered cues
        panel.select_none_button.emit("clicked")
        panel.filter_dropdown.set_selected(4)  # CueStatus.FAILED
        failed_rows = _list_children(panel.cue_list_box)
        assert [r.cue_index for r in failed_rows] == [1, 3, 5]

        failed_rows[0].check_button.set_active(True)  # index 1
        recorder["selection_changed"].clear()
        self._simulate_shift_toggle(panel, failed_rows[2])  # index 5
        assert panel.get_selected_indices() == [1, 3, 5]
        assert recorder["selection_changed"] == [[1, 3, 5]]
        assert all(r.check_button.get_active() for r in failed_rows)

    def test_select_all_and_none_respect_filter_and_pagination(self, panel_factory):
        total = 212
        entries = [_cue(f"Cue {i}", i * 1000, i * 1000 + 800) for i in range(total)]
        doc = _doc(*entries)
        session = TranslationSession()
        session.snapshot_document(doc)
        session.mark_failed(doc.entries[3], "Timeout")
        session.mark_failed(doc.entries[205], "Timeout")

        panel, recorder = panel_factory(document=doc, session=session)

        # Clicking "All" on All filter checks EVERY matching cue, including beyond RENDER_LIMIT
        panel.select_all_button.emit("clicked")
        assert panel.get_selected_indices() == list(range(total))
        assert panel.selected_scope == "selected"
        assert panel.selection_count_label.get_text() == f"{total} selected"
        assert panel.translate_button.get_label() == f"Translate {total} Selected"
        assert recorder["selection_changed"][-1] == list(range(total))

        initial_children = _list_children(panel.cue_list_box)
        assert all(
            r.check_button.get_active()
            for r in initial_children[: TranslationPanel.RENDER_LIMIT]
        )

        # Expanding "Show more" renders remaining rows already checked
        initial_children[-1].emit("activated")
        expanded_rows = _list_children(panel.cue_list_box)
        assert len(expanded_rows) == total
        assert all(r.check_button.get_active() for r in expanded_rows[200:])

        # Clicking "None" clears all 212 indices and updates UI
        panel.select_none_button.emit("clicked")
        assert panel.get_selected_indices() == []
        assert recorder["selection_changed"][-1] == []
        assert panel.selection_count_label.get_text() == "Select lines to translate"
        assert panel.select_none_button.get_sensitive() is False
        assert panel.translate_button.get_sensitive() is False
        assert all(not r.check_button.get_active() for r in expanded_rows)

        # Switch back to All scope, filter to Failed ([3, 205]), click All
        panel.scope_dropdown.set_selected(0)
        panel.filter_dropdown.set_selected(4)  # Failed
        panel.select_all_button.emit("clicked")
        assert panel.get_selected_indices() == [3, 205]
        assert panel.selected_scope == "selected"
        assert panel.selection_count_label.get_text() == "2 selected"
        assert panel.translate_button.get_label() == "Translate 2 Selected"

        # Filter with zero matches disables All, keeps None enabled while selection non-empty
        panel.filter_dropdown.set_selected(3)  # Edited (none)
        assert panel.select_all_button.get_sensitive() is False
        assert panel.select_none_button.get_sensitive() is True

    def test_row_body_activation_navigates_without_wiping_checkboxes(
        self, panel_factory
    ):
        doc = _doc(_cue("First"), _cue("Second"), _cue("Third"))
        panel, recorder = panel_factory(document=doc)
        cue_rows = _list_children(panel.cue_list_box)

        cue_rows[0].check_button.set_active(True)
        cue_rows[2].check_button.set_active(True)
        recorder["selection_changed"].clear()

        # Activating row 1 body navigates editor via on_select without clearing checks
        panel.cue_list_box.emit("row-activated", cue_rows[1])
        assert recorder["selected"] == [1]
        assert cue_rows[1].has_css_class("accent")
        assert panel.get_selected_indices() == [0, 2]
        assert cue_rows[0].check_button.get_active() is True
        assert cue_rows[1].check_button.get_active() is False
        assert cue_rows[2].check_button.get_active() is True
        assert recorder["selection_changed"] == []

    def test_set_selected_indices_auto_select_scope_and_no_feedback_loop(
        self, panel_factory
    ):
        doc = _doc(
            _cue("Zero"),
            _cue("One"),
            _cue("Two"),
            _cue("Three"),
            _cue("Four"),
        )
        panel, recorder = panel_factory(document=doc)
        cue_rows = _list_children(panel.cue_list_box)

        # Single selection with auto_select_scope=True does NOT switch scope
        panel.set_selected_indices([1], auto_select_scope=True)
        assert panel.get_selected_indices() == [1]
        assert panel.selected_scope == "all"
        assert recorder["selection_changed"] == []
        assert [r.check_button.get_active() for r in cue_rows] == [
            False,
            True,
            False,
            False,
            False,
        ]

        # Multi-selection with auto_select_scope=True switches scope without firing callback
        panel.set_selected_indices([4, 0, 2, -3, 99], auto_select_scope=True)
        assert panel.get_selected_indices() == [0, 2, 4]
        assert panel.selected_scope == "selected"
        assert recorder["selection_changed"] == []
        assert [r.check_button.get_active() for r in cue_rows] == [
            True,
            False,
            True,
            False,
            True,
        ]
        assert panel.selection_count_label.get_text() == "3 selected"
        assert panel.select_none_button.get_sensitive() is True
        assert panel.translate_button.get_label() == "Translate 3 Selected"
        assert panel.translate_button.get_sensitive() is True

    def test_selection_controls_disabled_while_running_and_hidden_when_empty(
        self, panel_factory, clean_secret_store
    ):
        doc = _doc(_cue("Alpha"), _cue("Beta"))
        started = threading.Event()
        release = threading.Event()

        class BlockingService:
            def translate_document(self, document, settings, *, indices=None, **_kwargs):
                started.set()
                release.wait(timeout=3.0)
                return TranslationRunResult(
                    translations={i: f"TR:{document.entries[i].text}" for i in indices}
                )

        panel, _recorder = panel_factory(document=doc, service=BlockingService())
        cue_rows = _list_children(panel.cue_list_box)
        cue_rows[0].check_button.set_active(True)

        assert panel.start_translation() is True
        assert started.wait(timeout=2.0)

        # Busy state disables per-row checkboxes and All/None buttons
        assert panel.select_all_button.get_sensitive() is False
        assert panel.select_none_button.get_sensitive() is False
        assert all(not r.check_button.get_sensitive() for r in cue_rows)

        release.set()
        _wait_until(lambda: not panel.is_running)

        refreshed_rows = _list_children(panel.cue_list_box)
        assert panel.select_all_button.get_sensitive() is True
        assert panel.select_none_button.get_sensitive() is True
        assert all(r.check_button.get_sensitive() for r in refreshed_rows)

        # Empty document hides selection bar
        panel.set_document(_doc(), TranslationSession())
        assert panel.selection_bar.get_visible() is False
        assert panel.get_selected_indices() == []

        # Backwards compatibility: panel works cleanly without on_selection_changed
        win = Gtk.Window()
        try:
            minimal = TranslationPanel(
                win,
                _doc(_cue("Solo")),
                TranslationSession(),
                TranslationSettings(),
                secret_store=clean_secret_store,
            )
            win.set_child(minimal)
            solo_rows = _list_children(minimal.cue_list_box)
            solo_rows[0].check_button.set_active(True)
            assert minimal.get_selected_indices() == [0]
            assert minimal.selected_scope == "selected"
        finally:
            win.destroy()

    def test_toggle_reference_button_wiring_and_standalone_callback(
        self, panel_factory, clean_secret_store
    ):
        panel, _recorder = panel_factory()
        btn = panel.toggle_reference_button
        assert btn.get_icon_name() == "view-reveal-symbolic"
        assert btn.get_focus_on_click() is False
        assert btn.has_css_class("flat")
        assert btn.get_action_name() == "win.toggle-reference"
        assert "Original Reference" in (btn.get_tooltip_text() or "")

        # Standalone callback mode syncs without feedback loops and emits user toggles.
        toggled_values: list[bool] = []
        win = Gtk.Window()
        try:
            standalone = TranslationPanel(
                win,
                _doc(_cue("One")),
                TranslationSession(),
                TranslationSettings(),
                secret_store=clean_secret_store,
                on_toggle_reference=toggled_values.append,
            )
            win.set_child(standalone)
            sbtn = standalone.toggle_reference_button
            assert sbtn.get_action_name() is None
            standalone.set_reference_toggle_state(True, sensitive=True)
            assert sbtn.get_active() is True
            assert sbtn.get_sensitive() is True
            assert toggled_values == []

            sbtn.set_active(False)
            assert toggled_values == [False]
            sbtn.set_active(True)
            assert toggled_values == [False, True]
        finally:
            win.destroy()

    def test_worker_finished_flushes_before_marking_and_calls_on_run_finished(
        self, clean_secret_store
    ):
        doc = _doc(_cue("Hello"))
        session = TranslationSession()
        events: list[str] = []
        finished_results: list[TranslationRunResult] = []

        class InstantService:
            def translate_document(self, document, settings, *, indices=None, **_kwargs):
                return TranslationRunResult(translations={0: "[ES] Hello"})

        def on_before():
            events.append(f"flush:{session.get_status(doc.entries[0]).value}")

        def on_apply(translations, rtl_styles, description):
            events.append(f"apply:{session.get_status(doc.entries[0]).value}")
            doc.entries[0].text = translations[0]

        win = Gtk.Window()
        try:
            panel = TranslationPanel(
                win,
                doc,
                session,
                TranslationSettings(),
                secret_store=clean_secret_store,
                service=InstantService(),
                on_before_action=on_before,
                on_apply_translations=on_apply,
                on_run_finished=lambda res: (
                    events.append("run_finished"),
                    finished_results.append(res),
                ),
            )
            win.set_child(panel)
            assert panel.start_translation() is True
            _wait_until(lambda: not panel.is_running)

            # First flush is in _begin_translation; second flush in _on_worker_finished
            # runs BEFORE mark_translated and on_apply_translations.
            assert events == [
                "flush:untranslated",
                "flush:untranslated",
                "apply:translated",
                "run_finished",
            ]
            assert len(finished_results) == 1
            assert finished_results[0].translations == {0: "[ES] Hello"}
        finally:
            win.destroy()


@pytest.mark.integration
@_NEEDS_DISPLAY
class TestTranslationPanelPart3Regressions:
    def test_cancel_and_invalidate_guards_late_worker_callbacks_and_detaches(
        self, panel_factory
    ):
        doc = _doc(_cue("Hello"), _cue("World"))
        session = TranslationSession()
        started = threading.Event()
        release = threading.Event()
        cancel_seen = threading.Event()
        run_finished_calls = []

        class SlowProgressService:
            def translate_document(
                self,
                document,
                settings,
                *,
                cancel_event=None,
                on_progress=None,
                **_kwargs,
            ):
                started.set()
                release.wait(timeout=3.0)
                if cancel_event is not None and cancel_event.is_set():
                    cancel_seen.set()
                if on_progress is not None:
                    on_progress(
                        TranslationProgress(
                            completed=1,
                            total=2,
                            failed=0,
                            skipped=0,
                            current_batch=1,
                            total_batches=1,
                            message="Late progress",
                        )
                    )
                return TranslationRunResult(translations={0: "Late translation"})

        panel, recorder = panel_factory(
            document=doc,
            session=session,
            service=SlowProgressService(),
            on_run_finished=run_finished_calls.append,
        )

        # Also queue a debounced text edit before invalidating.
        panel.instructions_textview.get_buffer().set_text("Keep concise")
        assert panel._settings_debounce_id != 0

        assert panel.start_translation() is True
        assert started.wait(timeout=3.0)
        prev_run_id = panel._active_run_id

        # Queue another debounced text edit mid-run (or via buffer API) to verify timer cleared.
        panel.instructions_textview.get_buffer().set_text("Updated before close")
        assert panel._settings_debounce_id != 0

        panel.cancel_and_invalidate()
        assert panel.is_running is False
        assert panel.document is None
        assert panel._active_run_id > prev_run_id
        assert panel._settings_debounce_id == 0
        assert panel.settings.custom_instructions == "Updated before close"
        assert recorder["busy"] == [True, False]

        # Release worker so late GLib.idle_add progress and finish callbacks fire.
        release.set()
        assert cancel_seen.wait(timeout=3.0)
        time.sleep(0.05)
        _wait_until(lambda: True)

        assert doc.entries[0].text == "Hello"
        assert recorder["applied"] == []
        assert run_finished_calls == []
        assert session.get_status(doc.entries[0]) == CueStatus.UNTRANSLATED

    def test_window_destroy_and_close_guard_late_worker_callbacks(
        self, clean_secret_store
    ):
        for teardown_mode in ("close", "destroy", "widget_destroy"):
            doc = _doc(_cue("Line A"), _cue("Line B"))
            session = TranslationSession()
            started = threading.Event()
            release = threading.Event()
            cancel_seen = threading.Event()
            applied = []
            finished = []

            class SlowService:
                def translate_document(
                    self,
                    document,
                    settings,
                    *,
                    cancel_event=None,
                    on_progress=None,
                    **_kwargs,
                ):
                    started.set()
                    release.wait(timeout=3.0)
                    if cancel_event is not None and cancel_event.is_set():
                        cancel_seen.set()
                    if on_progress is not None:
                        on_progress(
                            TranslationProgress(
                                completed=1,
                                total=2,
                                failed=0,
                                skipped=0,
                                current_batch=1,
                                total_batches=1,
                                message="After destroy",
                            )
                        )
                    return TranslationRunResult(translations={0: "Mutated!"})

            win = Gtk.Window()
            panel = TranslationPanel(
                win,
                doc,
                session,
                TranslationSettings(),
                secret_store=clean_secret_store,
                service=SlowService(),
                on_apply_translations=lambda t, r, d: applied.append((t, r, d)),
                on_run_finished=finished.append,
            )
            win.set_child(panel)
            if teardown_mode in ("close", "destroy"):
                win.present()
                _wait_until(lambda: win.get_realized())

            assert panel.start_translation() is True
            assert started.wait(timeout=3.0)
            panel.glossary_textview.get_buffer().set_text("A = B")
            assert panel._settings_debounce_id != 0

            if teardown_mode == "close":
                win.close()
                _wait_until(lambda: panel._destroyed)
            elif teardown_mode == "destroy":
                win.destroy()
                _wait_until(lambda: panel._destroyed)
            else:
                panel.emit("destroy")
                win.destroy()

            assert panel._destroyed is True
            assert panel.document is None
            assert panel._settings_debounce_id == 0

            release.set()
            assert cancel_seen.wait(timeout=3.0)
            time.sleep(0.05)
            _wait_until(lambda: True)

            assert doc.entries[0].text == "Line A"
            assert applied == []
            assert finished == []

    def test_hiding_or_switching_stack_page_does_not_invalidate_running_job(
        self, clean_secret_store
    ):
        doc = _doc(_cue("Stay alive"))
        session = TranslationSession()
        started = threading.Event()
        release = threading.Event()
        applied = []

        class SlowService:
            def translate_document(self, document, settings, **_kwargs):
                started.set()
                release.wait(timeout=3.0)
                return TranslationRunResult(translations={0: "Still translated"})

        win = Gtk.Window()
        try:
            stack = Gtk.Stack()
            other = Gtk.Box()
            panel = TranslationPanel(
                win,
                doc,
                session,
                TranslationSettings(),
                secret_store=clean_secret_store,
                service=SlowService(),
                on_apply_translations=lambda t, r, d: applied.append(t),
            )
            stack.add_named(panel, "translation")
            stack.add_named(other, "subtitles")
            stack.set_visible_child_name("translation")
            win.set_child(stack)
            win.present()
            _wait_until(lambda: win.get_realized())

            assert panel.start_translation() is True
            assert started.wait(timeout=3.0)

            # Switching stack pages / hiding panel while window stays open must NOT cancel.
            stack.set_visible_child_name("subtitles")
            _wait_until(lambda: True)
            assert panel.is_running is True
            assert panel._destroyed is False

            release.set()
            _wait_until(lambda: not panel.is_running)
            assert applied == [{0: "Still translated"}]
        finally:
            win.destroy()

    def test_refresh_does_not_leak_check_buttons_or_gestures(self, panel_factory):
        doc = _doc(*[_cue(f"Cue {i}", i * 1000, i * 1000 + 800) for i in range(10)])
        panel, _recorder = panel_factory(document=doc)

        old_check_refs = []
        old_gesture_refs = []
        old_row_refs = []

        for _ in range(5):
            rows = _list_children(panel.cue_list_box)
            assert len(rows) == 10
            for row in rows:
                old_row_refs.append(weakref.ref(row))
                old_check_refs.append(weakref.ref(row.check_button))
                old_gesture_refs.append(weakref.ref(row.check_click_gesture))
            del row
            del rows
            panel.refresh()

        ctx = GLib.MainContext.default()
        for _ in range(10):
            while ctx.pending():
                ctx.iteration(False)
            gc.collect()

        leaked_checks = sum(ref() is not None for ref in old_check_refs)
        leaked_gestures = sum(ref() is not None for ref in old_gesture_refs)
        leaked_rows = sum(ref() is not None for ref in old_row_refs)
        assert leaked_checks == 0
        assert leaked_gestures == 0
        assert leaked_rows == 0

    def test_custom_and_non_canonical_language_codes_preserved_and_swappable(
        self, panel_factory
    ):
        panel, recorder = panel_factory(
            settings=TranslationSettings(
                source_language="en-GB",
                target_language="es-419",
                skip_comments=True,
            )
        )

        # Custom codes dynamically appended and selected without clobbering to auto/en
        assert panel._source_codes[panel.source_lang_dropdown.get_selected()] == "en-GB"
        assert panel._target_codes[panel.target_lang_dropdown.get_selected()] == "es-419"
        assert panel.swap_languages_button.get_sensitive() is True

        # Toggling an unrelated setting preserves custom codes verbatim
        panel.skip_comments_check.set_active(False)
        assert len(recorder["settings"]) == 1
        assert recorder["settings"][-1].source_language == "en-GB"
        assert recorder["settings"][-1].target_language == "es-419"
        assert recorder["settings"][-1].skip_comments is False

        # Swapping custom codes dynamically adds each to the opposite dropdown
        recorder["settings"].clear()
        panel.swap_languages_button.emit("clicked")
        assert panel.settings.source_language == "es-419"
        assert panel.settings.target_language == "en-GB"
        assert panel._source_codes[panel.source_lang_dropdown.get_selected()] == "es-419"
        assert panel._target_codes[panel.target_lang_dropdown.get_selected()] == "en-GB"
        assert len(recorder["settings"]) == 1
        assert recorder["settings"][-1].source_language == "es-419"
        assert recorder["settings"][-1].target_language == "en-GB"

        # Swapping back does not duplicate entries in dropdown models
        src_count_before = panel.source_lang_dropdown.get_model().get_n_items()
        tgt_count_before = panel.target_lang_dropdown.get_model().get_n_items()
        panel.swap_languages_button.emit("clicked")
        assert panel.settings.source_language == "en-GB"
        assert panel.settings.target_language == "es-419"
        assert panel.source_lang_dropdown.get_model().get_n_items() == src_count_before
        assert panel.target_lang_dropdown.get_model().get_n_items() == tgt_count_before

        # Non-canonical casing "zh-hans" matches "zh-Hans" without adding duplicates
        # and is preserved verbatim when toggling unrelated settings.
        tgt_count_before_zh = panel.target_lang_dropdown.get_model().get_n_items()
        panel.set_settings(
            TranslationSettings(
                source_language="auto",
                target_language="zh-hans",
                skip_comments=True,
            )
        )
        assert panel.target_lang_dropdown.get_model().get_n_items() == tgt_count_before_zh
        assert panel._target_codes[panel.target_lang_dropdown.get_selected()] == "zh-Hans"

        recorder["settings"].clear()
        panel.skip_comments_check.set_active(False)
        assert len(recorder["settings"]) == 1
        assert recorder["settings"][-1].source_language == "auto"
        assert recorder["settings"][-1].target_language == "zh-hans"

        # Non-canonical source + custom target swap cleanly and stay verbatim
        panel.set_settings(
            TranslationSettings(source_language="zh-hans", target_language="es-419")
        )
        recorder["settings"].clear()
        panel.swap_languages_button.emit("clicked")
        assert panel.settings.source_language == "es-419"
        assert panel.settings.target_language == "zh-hans"
        assert recorder["settings"][-1].source_language == "es-419"
        assert recorder["settings"][-1].target_language == "zh-hans"

    def test_instructions_and_glossary_debounced_without_keyring_lookup(
        self, panel_factory, clean_secret_store, monkeypatch
    ):
        lookup_calls = []
        orig_get_api_key = clean_secret_store.get_api_key

        def spy_get_api_key(provider_id):
            lookup_calls.append(provider_id)
            return orig_get_api_key(provider_id)

        monkeypatch.setattr(clean_secret_store, "get_api_key", spy_get_api_key)

        seen_run_settings = []

        class CapturingService:
            def translate_document(self, document, settings, **_kwargs):
                seen_run_settings.append(settings)
                return TranslationRunResult(translations={0: "TR"})

        panel, recorder = panel_factory(
            settings=TranslationSettings(provider="deepl"),
            secret_store=clean_secret_store,
            service=CapturingService(),
        )
        # Clear initial construction/refresh lookup count
        lookup_calls.clear()
        recorder["settings"].clear()

        # Rapid edits in instructions and glossary are debounced (no immediate emit)
        panel.instructions_textview.get_buffer().set_text("Line 1")
        panel.instructions_textview.get_buffer().set_text("Line 1\nLine 2")
        panel.glossary_textview.get_buffer().set_text("Foo = Bar")
        assert recorder["settings"] == []
        assert panel._settings_debounce_id != 0
        assert lookup_calls == []

        # Debounce timer fires once with coalesced values and ZERO keyring lookups
        _wait_until(lambda: len(recorder["settings"]) == 1, timeout=2.0)
        assert recorder["settings"][0].custom_instructions == "Line 1\nLine 2"
        assert recorder["settings"][0].glossary == "Foo = Bar"
        assert panel._settings_debounce_id == 0
        assert lookup_calls == []

        # start_translation() flushes pending edit before starting worker
        recorder["settings"].clear()
        panel.instructions_textview.get_buffer().set_text("Flushed on start")
        assert recorder["settings"] == []
        assert panel.start_translation() is True
        assert len(recorder["settings"]) == 1
        assert recorder["settings"][0].custom_instructions == "Flushed on start"
        assert panel._settings_debounce_id == 0
        _wait_until(lambda: not panel.is_running)
        assert seen_run_settings[-1].custom_instructions == "Flushed on start"

        # close() flushes pending edit immediately without keyring lookup
        lookup_calls.clear()
        recorder["settings"].clear()
        panel.glossary_textview.get_buffer().set_text("Flushed on close")
        assert recorder["settings"] == []
        panel.close()
        assert len(recorder["settings"]) == 1
        assert recorder["settings"][0].glossary == "Flushed on close"
        assert panel._settings_debounce_id == 0
        assert lookup_calls == []

        # set_document(None, None) flushes pending edit immediately
        recorder["settings"].clear()
        panel.instructions_textview.get_buffer().set_text("Flushed on detach")
        assert recorder["settings"] == []
        panel.set_document(None, None)
        assert len(recorder["settings"]) == 1
        assert recorder["settings"][0].custom_instructions == "Flushed on detach"
        assert panel._settings_debounce_id == 0

    def test_empty_selection_clears_accent_and_navigate_beyond_render_limit(
        self, panel_factory
    ):
        total = 215
        doc = _doc(*[_cue(f"Line {i}", i * 1000, i * 1000 + 800) for i in range(total)])
        panel, recorder = panel_factory(document=doc)

        # Select row 1 -> row 1 gets accent; clearing selection removes accent
        panel.set_selected_indices([1])
        rows = _list_children(panel.cue_list_box)
        assert rows[1].has_css_class("accent")
        assert panel._current_index == 1

        panel.set_selected_indices([])
        assert panel._current_index is None
        assert panel._last_accent_row is None
        assert not rows[1].has_css_class("accent")

        # Navigating backwards from 0 wraps to index 214 (> RENDER_LIMIT = 200)
        panel.set_selected_indices([0])
        assert len(panel._rows) == TranslationPanel.RENDER_LIMIT
        assert 214 not in panel._rows_by_index

        panel.previous_button.emit("clicked")
        assert recorder["selected"][-1] == 214
        assert 214 in panel._rows_by_index
        assert panel._rows_by_index[214].has_css_class("accent")
        assert not panel._rows_by_index[0].has_css_class("accent")
        assert panel._show_more_row is None

    def test_navigate_forward_past_render_limit_expands_and_keeps_pager(
        self, panel_factory
    ):
        total = 450
        doc = _doc(*[_cue(f"Line {i}", i * 1000, i * 1000 + 800) for i in range(total)])
        panel, recorder = panel_factory(document=doc)

        panel.set_selected_indices([199])
        assert len(panel._rows) == 200
        assert panel._rows_by_index[199].has_css_class("accent")

        panel.next_button.emit("clicked")
        assert recorder["selected"][-1] == 200
        assert 200 in panel._rows_by_index
        assert panel._rows_by_index[200].has_css_class("accent")
        assert not panel._rows_by_index[199].has_css_class("accent")
        assert len(panel._rows) == 400
        assert panel._show_more_row is not None
        assert "50 remaining" in panel._show_more_row.get_title()

    def test_auto_detect_source_label_is_translated(
        self, clean_secret_store, monkeypatch
    ):
        import gsub.widgets.translation_panel as tp_mod

        seen_messages = []
        orig_tr = tp_mod._

        def fake_tr(msg: str) -> str:
            seen_messages.append(msg)
            if msg == "Auto-detect":
                return "AUTO-DETECT-TRANSLATED"
            return orig_tr(msg)

        monkeypatch.setattr(tp_mod, "_", fake_tr)

        win = Gtk.Window()
        try:
            panel = TranslationPanel(
                win,
                _doc(_cue("Hello")),
                TranslationSession(),
                TranslationSettings(),
                secret_store=clean_secret_store,
            )
            win.set_child(panel)
            assert "Auto-detect" in seen_messages
            assert (
                panel.source_lang_dropdown.get_model().get_string(0)
                == "AUTO-DETECT-TRANSLATED"
            )
        finally:
            win.destroy()
