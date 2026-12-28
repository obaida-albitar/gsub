"""Widget and integration tests for BatchOperationsPanel translate trigger and BatchTranslateDialog.

GTK widget tests require a display (e.g. ``xvfb-run`` or an active desktop
session) and are skipped automatically when no ``Gdk.Display`` is available.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from gsub.commands.command import CommandManager
from gsub.commands.translation_commands import BatchTranslateCommand
from gsub.models import ASSStyle, SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
from gsub.resources import register_resources
from gsub.translation.models import (
    LANGUAGES,
    NetworkError,
    PROVIDER_ORDER,
    SOURCE_LANGUAGES,
    TranslationProgress,
    TranslationRunResult,
    TranslationSettings,
)
from gsub.translation.secrets import PROVIDER_ENV_VARS, SecretStore

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, GLib, Gtk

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


def _clear_provider_env(monkeypatch) -> None:
    for env_var in PROVIDER_ENV_VARS.values():
        monkeypatch.delenv(env_var, raising=False)


def _make_store(tmp_path) -> SecretStore:
    return SecretStore(config_dir=str(tmp_path), enable_keyring=False)


def _make_doc(
    texts: list[str],
    *,
    fmt: SubtitleFormat = SubtitleFormat.SRT,
    file_path: str | None = None,
) -> SubtitleDocument:
    entries = [
        SubtitleEntry(
            index=i + 1,
            start_time=TimeCode.from_milliseconds(i * 2000),
            end_time=TimeCode.from_milliseconds(i * 2000 + 1500),
            text=txt,
            style="Default",
        )
        for i, txt in enumerate(texts)
    ]
    styles = (
        [ASSStyle(name="Default", fontsize=20, encoding=1)]
        if fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        else []
    )
    return SubtitleDocument(
        format=fmt,
        entries=entries,
        styles=styles,
        file_path=file_path,
    )


def _make_item(
    texts: list[str],
    path: str,
    *,
    fmt: SubtitleFormat = SubtitleFormat.SRT,
    use_batch_item: bool = True,
):
    doc = _make_doc(texts, fmt=fmt, file_path=path)
    if use_batch_item:
        from gsub.widgets.batch_file_list import BatchFileItem

        return BatchFileItem(doc, path)
    return SimpleNamespace(document=doc, path=path, modified=False)


def _pump_until(predicate, *, timeout: float = 5.0) -> bool:
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while context.iteration(False):
            pass
        if predicate():
            # Drain any remaining queued idle callbacks.
            for _ in range(5):
                context.iteration(False)
            return True
        time.sleep(0.01)
    return bool(predicate())


# --- BatchOperationsPanel translate trigger ---------------------------------


def test_batch_operations_panel_emits_translate_requested():
    from gsub.widgets.batch_operations_panel import BatchOperationsPanel

    panel = BatchOperationsPanel()
    emitted: list[bool] = []
    panel.connect("translate-requested", lambda *_args: emitted.append(True))

    assert panel.translate_group is not None
    assert panel.translate_row is not None
    assert panel.translate_row.get_activatable() is True
    assert panel.translate_group.get_visible() is True
    assert panel.translate_row.get_sensitive() is True

    # Translate row uses the custom symbolic icon instead of the locale flag.
    icons: list[str] = []
    stack = [panel.translate_row]
    while stack:
        widget = stack.pop()
        if isinstance(widget, Gtk.Image):
            name = widget.get_icon_name()
            if name:
                icons.append(name)
        child = widget.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    assert "gsub-translate-symbolic" in icons
    assert "preferences-desktop-locale-symbolic" not in icons

    panel.translate_row.emit("activated")
    assert emitted == [True]


def test_batch_operations_panel_translate_row_stays_enabled_for_non_ass_formats():
    from gsub.widgets.batch_operations_panel import BatchOperationsPanel

    panel = BatchOperationsPanel()
    panel.set_ass_tools_visible(False)

    assert panel.resolution_group.get_visible() is False
    assert panel.assign_style_group.get_visible() is False
    assert panel.find_replace_group.get_visible() is True
    assert panel.find_replace_row.get_sensitive() is True
    assert panel.translate_group.get_visible() is True
    assert panel.translate_row.get_visible() is True
    assert panel.translate_row.get_sensitive() is True
    assert panel.has_any_operation() is False

    panel.reset()
    assert panel.translate_group.get_visible() is True
    assert panel.translate_row.get_sensitive() is True


# --- BatchTranslateDialog configuration & visibility ------------------------


def test_dialog_instantiation_and_provider_language_controls(monkeypatch, tmp_path, capfd):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)
    items = [
        _make_item(["Hello", "World"], "/tmp/Tom & Jerry <1>.srt"),
        _make_item(["Goodbye"], "/tmp/ep02.ass", fmt=SubtitleFormat.ASS, use_batch_item=False),
    ]
    initial = TranslationSettings(
        provider="google_free",
        source_language="en",
        target_language="fr",
        deepl_formality="more",
        skip_comments=False,
        apply_rtl_polish=False,
        custom_instructions="Keep concise",
        glossary="Hero = Héros",
        batch_size=15,
        timeout_seconds=45,
        openai_model="gpt-4o",
    )

    capfd.readouterr()
    dialog = BatchTranslateDialog(items, initial, secret_store=store)
    stderr = capfd.readouterr().err

    assert "Failed to set text" not in stderr
    assert dialog.get_content_width() == 520
    assert dialog.get_content_height() == 600
    assert dialog.summary_icon.get_icon_name() == "gsub-translate-symbolic"
    assert "2 selected files" in dialog.summary_label.get_text()
    assert "3 total cues" in dialog.summary_label.get_text()
    assert dialog.progress_section.get_visible() is False
    assert dialog.translate_button.get_label() == "Translate 2 Files"
    assert dialog.translate_button.get_sensitive() is True

    # Provider / language models cover full catalog
    assert dialog.provider_row.get_model().get_n_items() == len(PROVIDER_ORDER)
    assert dialog.source_lang_row.get_model().get_n_items() == len(SOURCE_LANGUAGES)
    assert dialog.target_lang_row.get_model().get_n_items() == len(LANGUAGES)

    # Initial values reflected in UI
    assert dialog.get_selected_provider() == "google_free"
    assert dialog.get_source_language() == "en"
    assert dialog.get_target_language() == "fr"
    assert dialog.get_deepl_formality() == "more"
    assert dialog.skip_comments_row.get_active() is False
    assert dialog.rtl_polish_row.get_active() is False
    assert dialog.get_custom_instructions() == "Keep concise"
    assert dialog.get_glossary() == "Hero = Héros"

    # DeepL formality row is hidden for non-DeepL providers and visible only for DeepL
    assert dialog.deepl_formality_row.get_visible() is False
    dialog.set_selected_provider("deepl")
    assert dialog.deepl_formality_row.get_visible() is True
    dialog.set_selected_provider("gemini")
    assert dialog.deepl_formality_row.get_visible() is False
    dialog.set_selected_provider("openai_compat")
    assert dialog.deepl_formality_row.get_visible() is False

    # build_settings reflects UI edits without mutating original settings object
    dialog.set_selected_provider("deepl")
    dialog.set_source_language("auto")
    dialog.set_target_language("ar")
    dialog.set_deepl_formality("prefer_less")
    dialog.skip_comments_row.set_active(True)
    dialog.rtl_polish_row.set_active(True)
    dialog.set_custom_instructions("Use Modern Standard Arabic")
    dialog.set_glossary("Subtitle = ترجمة")

    built = dialog.build_settings()
    assert built.provider == "deepl"
    assert built.source_language == "auto"
    assert built.target_language == "ar"
    assert built.deepl_formality == "prefer_less"
    assert built.skip_comments is True
    assert built.apply_rtl_polish is True
    assert built.custom_instructions == "Use Modern Standard Arabic"
    assert built.glossary == "Subtitle = ترجمة"
    # Preserved backend settings
    assert built.batch_size == 15
    assert built.timeout_seconds == 45
    assert built.openai_model == "gpt-4o"
    # Original input settings remain untouched
    assert initial.provider == "google_free"
    assert initial.target_language == "fr"


def test_dialog_missing_api_key_notice_and_configure_callback(monkeypatch, tmp_path):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)
    items = [_make_item(["Hello"], "/tmp/ep01.srt")]
    prefs_opened: list[bool] = []

    def _open_prefs() -> None:
        prefs_opened.append(True)
        store.set_api_key("deepl", "test-deepl-secret")

    dialog = BatchTranslateDialog(
        items,
        TranslationSettings(provider="google_free"),
        secret_store=store,
        on_open_preferences=_open_prefs,
    )

    # Google Free needs no API key
    assert dialog.api_key_warning_row.get_visible() is False
    assert dialog.translate_button.get_sensitive() is True

    # Switching to DeepL without a key shows warning & blocks translation
    dialog.set_selected_provider("deepl")
    assert dialog.api_key_warning_row.get_visible() is True
    assert dialog.translate_button.get_sensitive() is False
    assert "DEEPL_API_KEY" in (dialog.api_key_warning_row.get_subtitle() or "")
    assert dialog.start_translation() is False

    # Clicking Configure… invokes on_open_preferences and refreshes key status
    dialog.configure_key_button.emit("clicked")
    assert prefs_opened == [True]
    assert dialog.api_key_warning_row.get_visible() is False
    assert dialog.translate_button.get_sensitive() is True

    # Switching to Gemini (still unconfigured) shows warning again
    dialog.set_selected_provider("gemini")
    assert dialog.api_key_warning_row.get_visible() is True
    assert dialog.translate_button.get_sensitive() is False

    # Switching to Ollama local OpenAI-compatible preset requires no API key
    dialog.update_settings(
        TranslationSettings(
            provider="openai_compat",
            openai_preset="ollama",
            openai_base_url="http://localhost:11434/v1",
        ),
        sync_controls=True,
    )
    assert dialog.api_key_warning_row.get_visible() is False
    assert dialog.translate_button.get_sensitive() is True


# --- Async multi-file translation & atomic CommandManager round-trip --------


def test_async_multi_file_translation_and_undo_redo_roundtrip(monkeypatch, tmp_path):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)

    item1 = _make_item(["Hello", "How are you?"], "/tmp/ep01.srt")
    item2 = _make_item(["Good morning"], "/tmp/ep02.ass", fmt=SubtitleFormat.ASS)
    items = [item1, item2]

    worker_gate = threading.Event()
    started_event = threading.Event()
    captured_settings: list[TranslationSettings] = []

    class FakeService:
        def translate_document(
            self,
            document,
            settings,
            *,
            secret_store=None,
            cancel_event=None,
            on_progress=None,
        ):
            captured_settings.append(settings)
            started_event.set()
            worker_gate.wait(timeout=3.0)
            if on_progress is not None:
                on_progress(
                    TranslationProgress(
                        completed=len(document.entries),
                        total=len(document.entries),
                        failed=0,
                        skipped=0,
                        current_batch=1,
                        total_batches=1,
                        message="Completed batch 1 of 1.",
                    )
                )
            if document is item1.document:
                return TranslationRunResult(translations={0: "مرحبا", 1: "كيف حالك؟"})
            return TranslationRunResult(
                translations={0: "صباح الخير"},
                rtl_style_names=["Default"],
            )

    completed: list[tuple[BatchTranslateCommand, TranslationSettings, dict]] = []

    dialog = BatchTranslateDialog(
        items,
        TranslationSettings(provider="google_free", target_language="ar"),
        secret_store=store,
        service=FakeService(),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    assert dialog.start_translation() is True
    assert started_event.wait(timeout=2.0)

    # While running: progress shown, config disabled, Cancel destructive, cannot close directly
    assert dialog.is_running() is True
    assert dialog.get_can_close() is False
    assert dialog.progress_section.get_visible() is True
    assert dialog.provider_row.get_sensitive() is False
    assert dialog.source_lang_row.get_sensitive() is False
    assert dialog.target_lang_row.get_sensitive() is False
    assert dialog.close_button.get_sensitive() is False
    assert dialog.translate_button.get_label() == "Cancel"
    assert dialog.translate_button.has_css_class("destructive-action")

    # Release worker and wait for completion on main loop
    worker_gate.set()
    assert _pump_until(lambda: len(completed) == 1)

    assert dialog.is_running() is False
    assert dialog.get_can_close() is True
    assert dialog.provider_row.get_sensitive() is True
    assert dialog.close_button.get_sensitive() is True
    assert dialog.close_button.get_label() == "Done"
    assert dialog.close_button.has_css_class("suggested-action")
    assert dialog.translate_button.get_label() == "Translated"
    assert not dialog.translate_button.has_css_class("suggested-action")
    assert dialog.translate_button.get_sensitive() is False
    assert dialog.start_translation() is False
    assert dialog.progress_bar.get_fraction() == pytest.approx(1.0)

    rows = dialog.get_file_status_rows()
    assert [r.get_title() for r in rows] == ["ep01.srt", "ep02.ass"]
    assert rows[0].get_subtitle() == "Translated 2 cues"
    assert rows[1].get_subtitle() == "Translated 1 cue"

    # Documents MUST NOT have been mutated before executing the command!
    assert [e.text for e in item1.document.entries] == ["Hello", "How are you?"]
    assert [e.text for e in item2.document.entries] == ["Good morning"]
    assert item2.document.styles[0].encoding == 1
    assert item1.modified is False
    assert item2.modified is False

    cmd, active_settings, summary = completed[0]
    assert isinstance(cmd, BatchTranslateCommand)
    assert cmd.changed is True
    assert cmd.changed_count == 2
    assert cmd.applied_count == 3
    assert active_settings.target_language == "ar"
    assert summary["succeeded_files"] == 2
    assert summary["failed_files"] == 0
    assert summary["translated_files"] == 2
    assert summary["translated_cues"] == 3
    assert summary["cancelled"] is False
    assert summary["errors"] == {}
    assert len(captured_settings) == 2

    # Atomic CommandManager execute / undo / redo round-trip across all files
    manager = CommandManager()
    manager.execute(cmd)
    assert [e.text for e in item1.document.entries] == ["مرحبا", "كيف حالك؟"]
    assert [e.text for e in item2.document.entries] == ["صباح الخير"]
    assert item2.document.styles[0].encoding == -1
    assert item1.modified is True and item1.document.modified is True
    assert item2.modified is True and item2.document.modified is True

    manager.undo()
    assert [e.text for e in item1.document.entries] == ["Hello", "How are you?"]
    assert [e.text for e in item2.document.entries] == ["Good morning"]
    assert item2.document.styles[0].encoding == 1
    assert item1.modified is False and item1.document.modified is False
    assert item2.modified is False and item2.document.modified is False

    manager.redo()
    assert [e.text for e in item1.document.entries] == ["مرحبا", "كيف حالك؟"]
    assert [e.text for e in item2.document.entries] == ["صباح الخير"]
    assert item2.document.styles[0].encoding == -1
    assert item1.modified is True and item2.modified is True


# --- Partial failure handling -----------------------------------------------


@pytest.mark.parametrize("failure_mode", ["exception", "result_errors"])
def test_partial_failure_preserves_succeeded_file_and_reports_error(
    monkeypatch, tmp_path, failure_mode
):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)

    item1 = _make_item(["Hello", "World"], "/tmp/ep01.srt")
    item2 = _make_item(["Broken line"], "/tmp/ep02.srt")

    class PartiallyFailingService:
        def translate_document(self, document, settings, **kwargs):
            if document is item1.document:
                return TranslationRunResult(translations={0: "Bonjour", 1: "Monde"})
            if failure_mode == "exception":
                raise NetworkError("Connection timed out")
            return TranslationRunResult(
                translations={},
                errors={0: "Connection timed out"},
            )

    completed: list[tuple[BatchTranslateCommand, TranslationSettings, dict]] = []
    dialog = BatchTranslateDialog(
        [item1, item2],
        TranslationSettings(provider="google_free", target_language="fr"),
        secret_store=store,
        service=PartiallyFailingService(),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    assert dialog.start_translation() is True
    assert _pump_until(lambda: len(completed) == 1)

    cmd, _settings, summary = completed[0]
    assert cmd.changed is True
    assert cmd.changed_count == 1
    assert cmd.references_item(item1) is True
    assert cmd.references_item(item2) is False

    assert summary["succeeded_files"] == 1
    assert summary["failed_files"] == 1
    assert summary["translated_files"] == 1
    assert summary["translated_cues"] == 2
    assert summary["cancelled"] is False
    assert summary["errors"] == {"ep02.srt": "Connection timed out"}

    rows = dialog.get_file_status_rows()
    assert rows[0].get_subtitle() == "Translated 2 cues"
    assert rows[1].get_subtitle() == "Failed: Connection timed out"

    manager = CommandManager()
    manager.execute(cmd)
    assert [e.text for e in item1.document.entries] == ["Bonjour", "Monde"]
    assert [e.text for e in item2.document.entries] == ["Broken line"]
    assert item1.modified is True
    assert item2.modified is False

    manager.undo()
    assert [e.text for e in item1.document.entries] == ["Hello", "World"]
    assert item1.modified is False


# --- Cancellation preserving completed files & close-attempt guard ----------


def test_cancellation_via_close_attempt_preserves_completed_files(monkeypatch, tmp_path):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)

    item1 = _make_item(["First line"], "/tmp/ep01.srt")
    item2 = _make_item(["Second line"], "/tmp/ep02.srt")
    item3 = _make_item(["Third line"], "/tmp/ep03.srt")

    file1_in_progress = threading.Event()
    allow_file1_finish = threading.Event()
    called_docs: list[SubtitleDocument] = []

    class CancellableService:
        def translate_document(self, document, settings, *, cancel_event=None, **kwargs):
            called_docs.append(document)
            if document is item1.document:
                file1_in_progress.set()
                allow_file1_finish.wait(timeout=3.0)
                return TranslationRunResult(translations={0: "Primera línea"})
            raise AssertionError("Cancelled batch must not start translating later files")

    completed: list[tuple[BatchTranslateCommand, TranslationSettings, dict]] = []
    dialog = BatchTranslateDialog(
        [item1, item2, item3],
        TranslationSettings(provider="google_free", target_language="es"),
        secret_store=store,
        service=CancellableService(),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    assert dialog.start_translation() is True
    assert file1_in_progress.wait(timeout=2.0)

    # Attempt to close mid-run: Adw.Dialog blocks direct close and fires close-attempt -> cancel()
    assert dialog.get_can_close() is False
    dialog.emit("close-attempt")
    assert dialog._cancel_event is not None
    assert dialog._cancel_event.is_set() is True
    assert dialog.translate_button.get_label() == "Cancelling…"
    assert dialog.translate_button.get_sensitive() is False

    allow_file1_finish.set()
    assert _pump_until(lambda: len(completed) == 1)

    assert dialog.is_running() is False
    assert dialog.get_can_close() is True
    assert called_docs == [item1.document]

    cmd, _settings, summary = completed[0]
    assert cmd.changed is True
    assert cmd.changed_count == 1
    assert cmd.references_item(item1) is True
    assert cmd.references_item(item2) is False
    assert cmd.references_item(item3) is False

    assert summary["cancelled"] is True
    assert summary["succeeded_files"] == 1
    assert summary["translated_files"] == 1
    assert summary["cancelled_files"] == 2

    rows = dialog.get_file_status_rows()
    assert rows[0].get_subtitle() == "Translated 1 cue"
    assert rows[1].get_subtitle() == "Cancelled"
    assert rows[2].get_subtitle() == "Cancelled"

    manager = CommandManager()
    manager.execute(cmd)
    assert item1.document.entries[0].text == "Primera línea"
    assert item2.document.entries[0].text == "Second line"
    assert item3.document.entries[0].text == "Third line"

    manager.undo()
    assert item1.document.entries[0].text == "First line"


def test_mid_file_cancellation_preserves_partial_cues(monkeypatch, tmp_path):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)

    item1 = _make_item(["One"], "/tmp/ep01.srt")
    item2 = _make_item(["Two", "Three"], "/tmp/ep02.srt")
    item3 = _make_item(["Four"], "/tmp/ep03.srt")

    class MidFileCancelService:
        def translate_document(self, document, settings, *, cancel_event=None, **kwargs):
            if document is item1.document:
                return TranslationRunResult(translations={0: "Eins"})
            if document is item2.document:
                return TranslationRunResult(translations={0: "Zwei"}, cancelled=True)
            raise AssertionError("Should stop after mid-file cancellation")

    completed: list[tuple[BatchTranslateCommand, TranslationSettings, dict]] = []
    dialog = BatchTranslateDialog(
        [item1, item2, item3],
        TranslationSettings(provider="google_free", target_language="de"),
        secret_store=store,
        service=MidFileCancelService(),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    assert dialog.start_translation() is True
    assert _pump_until(lambda: len(completed) == 1)

    cmd, _settings, summary = completed[0]
    assert summary["cancelled"] is True
    assert summary["translated_files"] == 2
    assert summary["translated_cues"] == 2
    assert cmd.changed_count == 2

    rows = dialog.get_file_status_rows()
    assert rows[0].get_subtitle() == "Translated 1 cue"
    assert rows[1].get_subtitle() == "Cancelled (1 cue translated)"
    assert rows[2].get_subtitle() == "Cancelled"

    cmd.execute()
    assert item1.document.entries[0].text == "Eins"
    assert item2.document.entries[0].text == "Zwei"
    assert item2.document.entries[1].text == "Three"
    assert item3.document.entries[0].text == "Four"

    cmd.undo()
    assert item1.document.entries[0].text == "One"
    assert item2.document.entries[0].text == "Two"


def test_dialog_presents_cleanly_and_handles_empty_and_single_item(monkeypatch, tmp_path, capfd):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)

    empty_dlg = BatchTranslateDialog([], TranslationSettings(), secret_store=store)
    assert "No files selected" in empty_dlg.summary_label.get_text()
    assert empty_dlg.translate_button.get_sensitive() is False
    assert empty_dlg.start_translation() is False

    single_item = _make_item(["Only cue"], "/tmp/solo.srt")
    win = Adw.Window()
    dlg = BatchTranslateDialog(
        [single_item],
        TranslationSettings(provider="google_free", target_language="es"),
        secret_store=store,
    )
    assert "1 selected file" in dlg.summary_label.get_text()
    assert "1 total cue" in dlg.summary_label.get_text()
    assert dlg.translate_button.get_label() == "Translate 1 File"

    capfd.readouterr()
    try:
        win.present()
        dlg.present(win)
        context = GLib.MainContext.default()
        for _ in range(15):
            context.iteration(False)
        dlg.close_button.emit("clicked")
        for _ in range(10):
            context.iteration(False)
    finally:
        win.destroy()
        context = GLib.MainContext.default()
        for _ in range(10):
            context.iteration(False)

    err = "\n".join(
        line
        for line in capfd.readouterr().err.splitlines()
        if "accessibility bus" not in line
    )
    assert "Gtk-WARNING" not in err
    assert "Gtk-CRITICAL" not in err
    assert "Adwaita-WARNING" not in err


def test_real_translation_service_integration(monkeypatch, tmp_path):
    from gsub.translation.providers import GoogleFreeProvider
    from gsub.translation.service import TranslationService
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)

    item1 = _make_item(["Hello", "World"], "/tmp/a.srt")
    item2 = _make_item(["Good night"], "/tmp/b.ass", fmt=SubtitleFormat.ASS)

    def _fake_translate_batch(self, cues, settings, api_key="", *, cancel_event=None):
        return {cue.index: f"[{settings.target_language}] {cue.text}" for cue in cues}

    monkeypatch.setattr(GoogleFreeProvider, "translate_batch", _fake_translate_batch)

    completed: list[tuple[BatchTranslateCommand, TranslationSettings, dict]] = []
    dialog = BatchTranslateDialog(
        [item1, item2],
        TranslationSettings(provider="google_free", target_language="fr"),
        secret_store=store,
        service=TranslationService(secret_store=store),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    # Trigger via primary button click just like a user
    dialog.translate_button.emit("clicked")
    assert _pump_until(lambda: len(completed) == 1)

    cmd, active_settings, summary = completed[0]
    assert active_settings.provider == "google_free"
    assert summary["succeeded_files"] == 2
    assert summary["translated_cues"] == 3
    assert cmd.changed_count == 2

    manager = CommandManager()
    manager.execute(cmd)
    assert [e.text for e in item1.document.entries] == ["[fr] Hello", "[fr] World"]
    assert [e.text for e in item2.document.entries] == ["[fr] Good night"]

    manager.undo()
    assert [e.text for e in item1.document.entries] == ["Hello", "World"]
    assert [e.text for e in item2.document.entries] == ["Good night"]


def test_force_close_invalidates_late_worker_callbacks(monkeypatch, tmp_path):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)
    item1 = _make_item(["Hello"], "/tmp/late.srt")

    started = threading.Event()
    release = threading.Event()
    worker_done = threading.Event()

    class BlockingService:
        def translate_document(self, doc, settings, *, cancel_event=None, **_kwargs):
            started.set()
            release.wait(timeout=3.0)
            worker_done.set()
            return TranslationRunResult(translations={0: "Late translation"})

    completed = []
    win = Adw.Window()
    dlg = BatchTranslateDialog(
        [item1],
        TranslationSettings(provider="google_free", target_language="es"),
        secret_store=store,
        service=BlockingService(),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )
    try:
        dlg.present(win)
        assert dlg.start_translation() is True
        assert started.wait(timeout=2.0)

        # Force-closing mid-run cancels and invalidates late callbacks.
        dlg.force_close()
        _pump_until(lambda: not dlg.is_running())
        release.set()
        assert worker_done.wait(timeout=2.0)

        ctx = GLib.MainContext.default()
        for _ in range(25):
            ctx.iteration(False)

        assert completed == []
        assert item1.document.entries[0].text == "Hello"
    finally:
        release.set()
        win.destroy()


def test_auth_error_stops_batch_translation_early(monkeypatch, tmp_path):
    from gsub.translation.models import AuthError
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)
    item1 = _make_item(["One"], "/tmp/auth1.srt")
    item2 = _make_item(["Two"], "/tmp/auth2.srt")
    item3 = _make_item(["Three"], "/tmp/auth3.srt")

    calls = []

    class AuthFailingService:
        def translate_document(self, doc, settings, **_kwargs):
            calls.append(doc.file_path)
            raise AuthError("Invalid API key (401)")

    completed = []
    dlg = BatchTranslateDialog(
        [item1, item2, item3],
        TranslationSettings(provider="google_free", target_language="fr"),
        secret_store=store,
        service=AuthFailingService(),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    assert dlg.start_translation() is True
    assert _pump_until(lambda: len(completed) == 1)

    # Stopped immediately after the first AuthError instead of retrying remaining files.
    assert calls == ["/tmp/auth1.srt"]
    cmd, _st, summary = completed[0]
    assert cmd.changed is False
    assert summary["failed_files"] == 3
    assert len(summary["errors"]) == 3
    assert dlg.translate_button.get_label() == "Retry Failed (3)"
    assert dlg.translate_button.has_css_class("suggested-action")
    assert dlg.close_button.get_label() == "Close"
    assert not dlg.close_button.has_css_class("suggested-action")


# --- Post-complete Done/Close primary & setting change re-enable (#5) -------


def test_post_complete_all_succeeded_promotes_close_and_reenables_on_setting_change(
    monkeypatch, tmp_path
):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)
    store.set_api_key("deepl", "valid-deepl-key")

    item1 = _make_item(["Hello"], "/tmp/ep01.srt")
    item2 = _make_item(["World"], "/tmp/ep02.srt")
    calls: list[tuple[str, str]] = []

    class RecordingService:
        def translate_document(self, doc, settings, **_kwargs):
            calls.append((doc.file_path, settings.target_language))
            return TranslationRunResult(
                translations={0: f"[{settings.target_language}] {doc.entries[0].text}"}
            )

    completed = []
    dlg = BatchTranslateDialog(
        [item1, item2],
        TranslationSettings(provider="google_free", target_language="fr"),
        secret_store=store,
        service=RecordingService(),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    assert dlg.start_translation() is True
    assert _pump_until(lambda: len(completed) == 1)

    # All files succeeded -> Done/Close becomes primary suggested-action, translate disabled.
    assert dlg.close_button.get_label() == "Done"
    assert dlg.close_button.has_css_class("suggested-action")
    assert dlg.close_button.get_sensitive() is True
    assert dlg.translate_button.get_label() == "Translated"
    assert not dlg.translate_button.has_css_class("suggested-action")
    assert dlg.translate_button.get_sensitive() is False

    # Accidental click or start_translation() must NOT double-translate.
    dlg.translate_button.emit("clicked")
    assert dlg.start_translation() is False
    assert len(calls) == 2

    # Changing target language restores Translate button so user can re-run intentionally.
    dlg.set_target_language("es")
    assert dlg.translate_button.get_label() == "Translate 2 Files"
    assert dlg.translate_button.has_css_class("suggested-action")
    assert dlg.translate_button.get_sensitive() is True
    assert dlg.close_button.get_label() == "Close"
    assert not dlg.close_button.has_css_class("suggested-action")

    # Intentional second run translates both files with new target language.
    assert dlg.start_translation() is True
    assert _pump_until(lambda: len(completed) == 2)
    assert calls == [
        ("/tmp/ep01.srt", "fr"),
        ("/tmp/ep02.srt", "fr"),
        ("/tmp/ep01.srt", "es"),
        ("/tmp/ep02.srt", "es"),
    ]
    assert dlg.translate_button.get_sensitive() is False
    assert dlg.close_button.get_label() == "Done"
    assert dlg.close_button.has_css_class("suggested-action")

    # Changing provider, skip_comments, rtl_polish, or context also restores button state.
    dlg.set_selected_provider("deepl")
    assert dlg.translate_button.get_label() == "Translate 2 Files"
    assert dlg.translate_button.has_css_class("suggested-action")
    assert dlg.translate_button.get_sensitive() is True
    assert dlg.close_button.get_label() == "Close"
    assert not dlg.close_button.has_css_class("suggested-action")


def test_partial_failure_retry_failed_translates_only_failed_items(
    monkeypatch, tmp_path
):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)

    item1 = _make_item(["One"], "/tmp/ep01.srt")
    item2 = _make_item(["Two"], "/tmp/ep02.srt")
    item3 = _make_item(["Three"], "/tmp/ep03.srt")

    attempts: list[str] = []
    fail_item2 = {"value": True}

    class FlakyService:
        def translate_document(self, doc, settings, **_kwargs):
            attempts.append(doc.file_path)
            if doc is item2.document and fail_item2["value"]:
                raise NetworkError("Temporary outage")
            return TranslationRunResult(translations={0: f"[{settings.target_language}] {doc.entries[0].text}"})

    completed = []
    dlg = BatchTranslateDialog(
        [item1, item2, item3],
        TranslationSettings(provider="google_free", target_language="fr"),
        secret_store=store,
        service=FlakyService(),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    # First run: ep01 & ep03 succeed, ep02 fails.
    assert dlg.start_translation() is True
    assert _pump_until(lambda: len(completed) == 1)
    assert attempts == ["/tmp/ep01.srt", "/tmp/ep02.srt", "/tmp/ep03.srt"]

    assert dlg.translate_button.get_label() == "Retry Failed (1)"
    assert dlg.translate_button.has_css_class("suggested-action")
    assert dlg.translate_button.get_sensitive() is True
    assert dlg.close_button.get_label() == "Close"
    assert not dlg.close_button.has_css_class("suggested-action")

    # Apply first run's command (ep01 and ep03).
    completed[0][0].execute()
    assert item1.document.entries[0].text == "[fr] One"
    assert item2.document.entries[0].text == "Two"
    assert item3.document.entries[0].text == "[fr] Three"

    # Retry Failed: must translate ONLY ep02, leaving ep01 and ep03 untouched.
    attempts.clear()
    fail_item2["value"] = False
    dlg.translate_button.emit("clicked")
    assert _pump_until(lambda: len(completed) == 2)

    assert attempts == ["/tmp/ep02.srt"]
    retry_cmd, _st, retry_summary = completed[1]
    assert retry_summary["total_files"] == 1
    assert retry_summary["succeeded_files"] == 1
    assert retry_summary["failed_files"] == 0
    assert retry_cmd.changed_count == 1
    assert retry_cmd.references_item(item2) is True
    assert retry_cmd.references_item(item1) is False
    assert retry_cmd.references_item(item3) is False

    retry_cmd.execute()
    assert item1.document.entries[0].text == "[fr] One"
    assert item2.document.entries[0].text == "[fr] Two"
    assert item3.document.entries[0].text == "[fr] Three"

    # Already-succeeded rows kept their translated status and dialog is now Done.
    rows = dlg.get_file_status_rows()
    assert [r.get_subtitle() for r in rows] == [
        "Translated 1 cue",
        "Translated 1 cue",
        "Translated 1 cue",
    ]
    assert dlg.close_button.get_label() == "Done"
    assert dlg.close_button.has_css_class("suggested-action")
    assert dlg.translate_button.get_label() == "Translated"
    assert dlg.translate_button.get_sensitive() is False


def test_cancelled_batch_offers_retry_remaining_for_untranslated_items(
    monkeypatch, tmp_path
):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)

    item1 = _make_item(["First"], "/tmp/ep01.srt")
    item2 = _make_item(["Second"], "/tmp/ep02.srt")
    item3 = _make_item(["Third"], "/tmp/ep03.srt")

    attempts: list[str] = []
    file1_started = threading.Event()
    release_file1 = threading.Event()

    class CancelThenSucceedService:
        def translate_document(self, doc, settings, *, cancel_event=None, **_kwargs):
            attempts.append(doc.file_path)
            if doc is item1.document:
                file1_started.set()
                release_file1.wait(timeout=3.0)
            return TranslationRunResult(translations={0: f"[es] {doc.entries[0].text}"})

    completed = []
    dlg = BatchTranslateDialog(
        [item1, item2, item3],
        TranslationSettings(provider="google_free", target_language="es"),
        secret_store=store,
        service=CancelThenSucceedService(),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    assert dlg.start_translation() is True
    assert file1_started.wait(timeout=2.0)
    dlg.cancel()
    release_file1.set()
    assert _pump_until(lambda: len(completed) == 1)

    assert attempts == ["/tmp/ep01.srt"]
    assert dlg.translate_button.get_label() == "Retry Remaining (2)"
    assert dlg.translate_button.has_css_class("suggested-action")
    assert dlg.close_button.get_label() == "Close"
    assert not dlg.close_button.has_css_class("suggested-action")

    # Clicking Retry Remaining translates only ep02 & ep03.
    attempts.clear()
    dlg.translate_button.emit("clicked")
    assert _pump_until(lambda: len(completed) == 2)

    assert attempts == ["/tmp/ep02.srt", "/tmp/ep03.srt"]
    assert dlg.close_button.get_label() == "Done"
    assert dlg.close_button.has_css_class("suggested-action")
    assert dlg.translate_button.get_sensitive() is False

    # Changing target language in retry mode resets back to full Translate N Files.
    dlg.set_target_language("de")
    assert dlg.translate_button.get_label() == "Translate 3 Files"
    assert dlg.translate_button.has_css_class("suggested-action")
    assert dlg.translate_button.get_sensitive() is True


# --- Progress cancelling guard & completed+failed consistency (#11a, #11b) --


def test_cancelling_status_not_overwritten_by_queued_overall_progress(
    monkeypatch, tmp_path
):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)
    item1 = _make_item(["Line 1", "Line 2"], "/tmp/ep01.srt")

    in_worker = threading.Event()
    proceed_after_cancel = threading.Event()

    class ProgressAfterCancelService:
        def translate_document(self, doc, settings, *, on_progress=None, **_kwargs):
            in_worker.set()
            proceed_after_cancel.wait(timeout=3.0)
            if on_progress is not None:
                on_progress(
                    TranslationProgress(
                        completed=1,
                        total=2,
                        failed=0,
                        skipped=0,
                        current_batch=1,
                        total_batches=2,
                        message="Stale worker progress message",
                    )
                )
            return TranslationRunResult(translations={0: "Ligne 1"}, cancelled=True)

    completed = []
    dlg = BatchTranslateDialog(
        [item1],
        TranslationSettings(provider="google_free", target_language="fr"),
        secret_store=store,
        service=ProgressAfterCancelService(),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    assert dlg.start_translation() is True
    assert in_worker.wait(timeout=2.0)

    dlg.cancel()
    assert dlg.status_label.get_text() == "Cancelling after current step…"

    # Simulate a late queued overall progress callback arriving while still cancelling.
    dlg._on_overall_progress(dlg._run_id, 0.5, "File 1 of 1: ep01.srt — Translating…")
    assert dlg.status_label.get_text() == "Cancelling after current step…"

    proceed_after_cancel.set()
    assert _pump_until(lambda: len(completed) == 1)
    assert "Stale worker progress message" not in dlg.status_label.get_text()
    assert "Cancelled" in dlg.status_label.get_text()


def test_row_progress_text_counts_completed_plus_failed_consistently(
    monkeypatch, tmp_path
):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)
    item1 = _make_item([f"Line {i}" for i in range(40)], "/tmp/ep01.srt")

    progress_emitted = threading.Event()
    allow_finish = threading.Event()

    class FailedBatchProgressService:
        def translate_document(self, doc, settings, *, on_progress=None, **_kwargs):
            if on_progress is not None:
                on_progress(
                    TranslationProgress(
                        completed=0,
                        total=40,
                        failed=20,
                        skipped=0,
                        current_batch=1,
                        total_batches=2,
                        message="Completed batch 1 of 2.",
                    )
                )
            progress_emitted.set()
            allow_finish.wait(timeout=3.0)
            return TranslationRunResult(
                translations={i: f"T{i}" for i in range(20, 40)},
                errors={i: "Batch 1 failed" for i in range(20)},
            )

    completed = []
    dlg = BatchTranslateDialog(
        [item1],
        TranslationSettings(provider="google_free", target_language="fr"),
        secret_store=store,
        service=FailedBatchProgressService(),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    assert dlg.start_translation() is True
    assert progress_emitted.wait(timeout=2.0)

    # Pump main loop until the row subtitle reflects the progress callback.
    rows = dlg.get_file_status_rows()
    assert _pump_until(lambda: "(20/40)" in (rows[0].get_subtitle() or ""))
    assert rows[0].get_subtitle() == "Translating… (20/40)"
    assert dlg.progress_bar.get_fraction() == pytest.approx(0.5)

    allow_finish.set()
    assert _pump_until(lambda: len(completed) == 1)
    # Partial failure file is retryable via Retry Failed (1).
    assert dlg.translate_button.get_label() == "Retry Failed (1)"
    assert dlg.translate_button.has_css_class("suggested-action")


# --- Mid-file AuthError preserves completed batch translations (#11c) -------


def test_mid_file_auth_error_preserves_completed_batch_and_retries_remaining_cues(
    monkeypatch, tmp_path
):
    from gsub.translation.models import AuthError
    from gsub.translation.providers import GoogleFreeProvider
    from gsub.translation.service import TranslationService
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)

    item1 = _make_item(
        ["Hello {\\b1}Batch1-A{\\b0}", "Batch1-B", "Batch2-C", "Batch2-D"],
        "/tmp/ep01.ass",
        fmt=SubtitleFormat.ASS,
    )
    item2 = _make_item(["Second file"], "/tmp/ep02.srt")

    batch_calls: list[list[int]] = []
    auth_fail_on_second_batch = {"active": True}

    def _fake_translate_batch(self, cues, settings, api_key="", *, cancel_event=None):
        indices = [c.index for c in cues]
        batch_calls.append(indices)
        if auth_fail_on_second_batch["active"] and len(batch_calls) == 2:
            raise AuthError("Token expired mid-file (401)")
        return {c.index: f"مرحبا {c.text}" for c in cues}

    monkeypatch.setattr(GoogleFreeProvider, "translate_batch", _fake_translate_batch)

    completed = []
    dlg = BatchTranslateDialog(
        [item1, item2],
        TranslationSettings(
            provider="google_free",
            target_language="ar",
            batch_size=2,
            apply_rtl_polish=True,
        ),
        secret_store=store,
        service=TranslationService(secret_store=store),
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    assert dlg.start_translation() is True
    assert _pump_until(lambda: len(completed) == 1)

    # Batch 1 succeeded, batch 2 raised AuthError -> file 2 was not attempted.
    assert batch_calls == [[0, 1], [2, 3]]
    cmd1, _st1, summary1 = completed[0]
    assert cmd1.changed is True
    assert cmd1.changed_count == 1
    assert cmd1.applied_count == 2
    assert summary1["translated_files"] == 1
    assert summary1["translated_cues"] == 2
    assert summary1["failed_files"] == 2

    rows = dlg.get_file_status_rows()
    assert "Token expired mid-file (401)" in (rows[0].get_subtitle() or "")
    assert "2 cues translated" in (rows[0].get_subtitle() or "")
    assert "Token expired mid-file (401)" in (rows[1].get_subtitle() or "")
    assert dlg.translate_button.get_label() == "Retry Failed (2)"

    # Apply batch 1's preserved translations (including ASS RTL style encoding) and verify undo/redo.
    manager = CommandManager()
    manager.execute(cmd1)
    assert "مرحبا" in item1.document.entries[0].text
    assert "{\\b1}" in item1.document.entries[0].text
    assert item1.document.entries[1].text.startswith("مرحبا Batch1-B")
    assert item1.document.entries[2].text == "Batch2-C"
    assert item1.document.entries[3].text == "Batch2-D"
    assert item1.document.styles[0].encoding == -1
    assert item2.document.entries[0].text == "Second file"

    # Fix auth and click Retry Failed (2): ep01 translates ONLY remaining cues [2, 3], plus ep02!
    batch_calls.clear()
    auth_fail_on_second_batch["active"] = False
    dlg.translate_button.emit("clicked")
    assert _pump_until(lambda: len(completed) == 2)

    assert batch_calls == [[2, 3], [0]]
    cmd2, _st2, summary2 = completed[1]
    assert cmd2.changed is True
    assert cmd2.changed_count == 2
    assert cmd2.applied_count == 3
    assert summary2["failed_files"] == 0

    manager.execute(cmd2)
    assert "مرحبا" in item1.document.entries[0].text
    assert item1.document.entries[2].text.startswith("مرحبا Batch2-C")
    assert item1.document.entries[3].text.startswith("مرحبا Batch2-D")
    assert item2.document.entries[0].text.startswith("مرحبا Second file")

    assert dlg.close_button.get_label() == "Done"
    assert dlg.close_button.has_css_class("suggested-action")
    assert dlg.translate_button.get_sensitive() is False


# --- cancel_and_invalidate() blocks all late callbacks (#1) -----------------


def test_cancel_and_invalidate_ignores_all_late_callbacks(monkeypatch, tmp_path):
    from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

    _clear_provider_env(monkeypatch)
    store = _make_store(tmp_path)
    item1 = _make_item(["Hello"], "/tmp/ep01.srt")

    completed = []
    dlg = BatchTranslateDialog(
        [item1],
        TranslationSettings(provider="google_free", target_language="es"),
        secret_store=store,
        on_complete=lambda cmd, st, summary: completed.append((cmd, st, summary)),
    )

    cancel_ev = threading.Event()
    dlg._running = True
    dlg._cancel_event = cancel_ev
    old_run_id = dlg._run_id
    initial_status = dlg.status_label.get_text()
    initial_row_sub = dlg.get_file_status_rows()[0].get_subtitle()

    dlg.cancel_and_invalidate()

    assert dlg._invalidated is True
    assert dlg._run_id == old_run_id + 1
    assert cancel_ev.is_set() is True
    assert dlg.is_running() is False
    assert dlg.start_translation() is False

    # Late callbacks with BOTH old_run_id and current _run_id must be ignored.
    for rid in (old_run_id, dlg._run_id):
        assert dlg._on_overall_progress(rid, 0.75, "Late progress") == GLib.SOURCE_REMOVE
        assert (
            dlg._on_file_status_update(rid, 0, "translated", "Late row status")
            == GLib.SOURCE_REMOVE
        )
        assert (
            dlg._on_worker_finished(
                rid,
                [(item1, {0: "Hola"}, [])],
                TranslationSettings(provider="google_free", target_language="es"),
                {
                    "total_files": 1,
                    "succeeded_files": 1,
                    "failed_files": 0,
                    "cancelled_files": 0,
                    "skipped_files": 0,
                    "translated_files": 1,
                    "translated_cues": 1,
                    "failed_cues": 0,
                    "skipped_cues": 0,
                    "cancelled": False,
                    "errors": {},
                    "provider": "google_free",
                    "source_language": "auto",
                    "target_language": "es",
                },
                {0: "translated"},
                {0: {0}},
            )
            == GLib.SOURCE_REMOVE
        )

    assert dlg.status_label.get_text() == initial_status
    assert dlg.get_file_status_rows()[0].get_subtitle() == initial_row_sub
    assert completed == []
    assert item1.document.entries[0].text == "Hello"

