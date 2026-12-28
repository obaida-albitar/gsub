"""Batch subtitle translation dialog with live per-file progress and undoable apply."""

from __future__ import annotations

from dataclasses import dataclass
import inspect
import os
import threading
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk  # noqa: E402

from gsub.commands.translation_commands import BatchTranslateCommand  # noqa: E402
from gsub.models import SubtitleFormat  # noqa: E402
from gsub.parsers.ass_validator import find_styles_needing_rtl_encoding  # noqa: E402
from gsub.resources import get_translator  # noqa: E402
from gsub.translation.models import (  # noqa: E402
    AuthError,
    LANGUAGES,
    PROVIDER_ORDER,
    SOURCE_LANGUAGES,
    TranslationCancelledError,
    TranslationProgress,
    TranslationRunResult,
    TranslationSettings,
    VALID_DEEPL_FORMALITIES,
    get_language_name,
    is_rtl_language,
)
from gsub.translation.providers import get_provider  # noqa: E402
from gsub.translation.secrets import SecretStore  # noqa: E402
from gsub.translation.service import TranslationService  # noqa: E402

_ = get_translator()

_DEEPL_FORMALITY_LABELS: dict[str, str] = {
    "default": _("Default"),
    "more": _("More Formal"),
    "less": _("Less Formal"),
    "prefer_more": _("Prefer More Formal"),
    "prefer_less": _("Prefer Less Formal"),
}

_STATUS_ICON_CLASSES: tuple[str, ...] = ("success", "warning", "error", "dim-label")


def _item_display_name(item: Any, index: int) -> str:
    """Resolve a human-readable filename for a batch item."""
    for attr in ("display_name", "filename"):
        val = getattr(item, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for attr in ("file_path", "path"):
        val = getattr(item, attr, None)
        if isinstance(val, str) and val.strip():
            base = os.path.basename(val.strip())
            if base:
                return base
    doc = getattr(item, "document", None)
    doc_path = getattr(doc, "file_path", None) if doc is not None else None
    if isinstance(doc_path, str) and doc_path.strip():
        base = os.path.basename(doc_path.strip())
        if base:
            return base
    return _("File {number}").format(number=index + 1)


def _item_cue_count(item: Any) -> int:
    """Return the number of subtitle entries in ``item.document``."""
    doc = getattr(item, "document", None)
    entries = getattr(doc, "entries", None) if doc is not None else None
    return len(entries) if entries is not None else 0


def _format_summary_text(file_count: int, cue_count: int) -> str:
    if file_count <= 0:
        return _("No files selected for translation")
    file_word = _("file") if file_count == 1 else _("files")
    cue_word = _("cue") if cue_count == 1 else _("cues")
    return _("Translating {files} selected {file_word} ({cues} total {cue_word})").format(
        files=file_count,
        file_word=file_word,
        cues=cue_count,
        cue_word=cue_word,
    )


def _format_translate_button_label(file_count: int) -> str:
    if file_count == 1:
        return _("Translate 1 File")
    return _("Translate {count} Files").format(count=file_count)


def _format_cue_count_status(translated: int, failed: int = 0) -> str:
    cue_word = _("cue") if translated == 1 else _("cues")
    if failed > 0:
        return _("Translated {translated} {cue_word} ({failed} failed)").format(
            translated=translated,
            cue_word=cue_word,
            failed=failed,
        )
    return _("Translated {translated} {cue_word}").format(
        translated=translated,
        cue_word=cue_word,
    )


def _make_text_box(
    initial_text: str,
    *,
    min_height: int = 64,
) -> tuple[Gtk.Frame, Gtk.TextView]:
    """Create a framed, scrollable, word-wrapped TextView."""
    text_view = Gtk.TextView(
        wrap_mode=Gtk.WrapMode.WORD_CHAR,
        top_margin=6,
        bottom_margin=6,
        left_margin=8,
        right_margin=8,
    )
    text_view.get_buffer().set_text(initial_text or "")
    scroller = Gtk.ScrolledWindow(
        hscrollbar_policy=Gtk.PolicyType.NEVER,
        vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
        min_content_height=min_height,
        max_content_height=120,
    )
    scroller.set_child(text_view)
    frame = Gtk.Frame()
    frame.set_child(scroller)
    return frame, text_view


def _get_text_view_text(text_view: Gtk.TextView) -> str:
    buf = text_view.get_buffer()
    return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)


def _set_text_view_text(text_view: Gtk.TextView, text: str) -> None:
    text_view.get_buffer().set_text(text or "")


@dataclass
class _FileStatusEntry:
    item: Any
    display_name: str
    row: Adw.ActionRow
    status_stack: Gtk.Stack
    status_icon: Gtk.Image
    spinner: Gtk.Spinner
    status_kind: str = "pending"
    status_text: str = ""


class BatchTranslateDialog(Adw.Dialog):
    """Modal dialog for translating multiple selected batch files asynchronously.

    Runs :meth:`TranslationService.translate_document` sequentially over the
    selected batch items on a background thread without mutating documents
    directly. On completion (including partial failures or cancellation), it
    builds a single :class:`BatchTranslateCommand` from all translated files and
    passes ``(command, active_settings, summary)`` to ``on_complete`` so the
    caller can execute it through the batch ``CommandManager``.
    """

    __gtype_name__ = "GsubBatchTranslateDialog"

    def __init__(
        self,
        items,
        settings: Optional[TranslationSettings] = None,
        *,
        secret_store: Optional[SecretStore] = None,
        service: Optional[TranslationService] = None,
        on_complete: Optional[
            Callable[[BatchTranslateCommand, TranslationSettings, dict[str, Any]], None]
        ] = None,
        on_open_preferences: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__()

        self.items: list[Any] = list(items or [])
        self._base_settings: TranslationSettings = (
            TranslationSettings.from_dict(settings.to_dict())
            if isinstance(settings, TranslationSettings)
            else TranslationSettings()
        )
        self._secret_store: SecretStore = (
            secret_store if secret_store is not None else SecretStore()
        )
        self._service: TranslationService = (
            service
            if service is not None
            else TranslationService(secret_store=self._secret_store)
        )
        self._on_complete = on_complete
        self._on_open_preferences = on_open_preferences

        self._running: bool = False
        self._cancelling: bool = False
        self._invalidated: bool = False
        self._missing_api_key: bool = False
        self._run_id: int = 0
        self._cancel_event: Optional[threading.Event] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._last_summary: Optional[dict[str, Any]] = None
        self._last_command: Optional[BatchTranslateCommand] = None
        self._file_entries: list[_FileStatusEntry] = []
        self._post_run_mode: str = "idle"  # "idle" | "done" | "retry"
        self._item_outcomes: list[str] = ["pending"] * len(self.items)
        self._item_completed_cues: dict[int, set[int]] = {}
        self._retry_indices: list[int] = []

        self._provider_ids: list[str] = list(PROVIDER_ORDER)
        self._source_choices: list[tuple[str, str]] = list(SOURCE_LANGUAGES)
        if not any(code == self._base_settings.source_language for code, _ in self._source_choices):
            code = self._base_settings.source_language
            self._source_choices.append((code, get_language_name(code)))

        self._target_choices: list[tuple[str, str]] = list(LANGUAGES)
        if not any(code == self._base_settings.target_language for code, _ in self._target_choices):
            code = self._base_settings.target_language
            self._target_choices.append((code, get_language_name(code)))

        self._formality_choices: list[tuple[str, str]] = [
            (code, _DEEPL_FORMALITY_LABELS.get(code, code))
            for code in VALID_DEEPL_FORMALITIES
        ]

        self.set_title(_("Batch Translate"))
        self.set_content_width(520)
        self.set_content_height(600)

        self._build_ui()
        self._connect_signals()
        self._sync_provider_ui()

    def _build_ui(self) -> None:
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())

        scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            vexpand=True,
        )

        clamp = Adw.Clamp(
            maximum_size=520,
            tightening_threshold=480,
            margin_start=16,
            margin_end=16,
            margin_top=12,
            margin_bottom=16,
        )

        content_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=16,
        )

        # --- Summary banner ---
        total_cues = sum(_item_cue_count(it) for it in self.items)
        summary_card = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
            margin_top=0,
            margin_bottom=0,
        )
        summary_card.add_css_class("card")
        summary_inner = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
            margin_start=14,
            margin_end=14,
            margin_top=10,
            margin_bottom=10,
            hexpand=True,
        )
        summary_icon = Gtk.Image.new_from_icon_name("gsub-translate-symbolic")
        summary_icon.add_css_class("dim-label")
        self.summary_icon = summary_icon
        self.summary_label = Gtk.Label(
            label=_format_summary_text(len(self.items), total_cues),
            xalign=0,
            wrap=True,
            hexpand=True,
        )
        self.summary_label.add_css_class("heading")
        summary_inner.append(summary_icon)
        summary_inner.append(self.summary_label)
        summary_card.append(summary_inner)
        content_box.append(summary_card)

        # --- Progress & Per-File Status section (shown once translation starts) ---
        self.progress_section = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=10,
            visible=False,
        )
        self.progress_group = Adw.PreferencesGroup(title=_("Progress"))

        progress_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        progress_card.add_css_class("card")
        progress_inner = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_start=14,
            margin_end=14,
            margin_top=12,
            margin_bottom=12,
        )
        self.status_label = Gtk.Label(
            label=_("Ready"),
            xalign=0,
            wrap=True,
        )
        self.progress_bar = Gtk.ProgressBar(show_text=True)
        progress_inner.append(self.status_label)
        progress_inner.append(self.progress_bar)
        progress_card.append(progress_inner)
        self.progress_group.add(progress_card)
        self.progress_section.append(self.progress_group)

        self.file_status_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.file_status_list.add_css_class("boxed-list")
        self._populate_file_status_rows()

        file_scroller = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            min_content_height=140,
            max_content_height=220,
        )
        file_scroller.set_child(self.file_status_list)
        self.progress_section.append(file_scroller)
        content_box.append(self.progress_section)

        # --- Configuration group ---
        self.config_group = Adw.PreferencesGroup(title=_("Translation Settings"))

        # Provider ComboRow
        self.provider_row = Adw.ComboRow(title=_("Provider"))
        self.provider_row.set_model(
            Gtk.StringList.new([get_provider(pid).display_name for pid in self._provider_ids])
        )
        self.provider_row.set_selected(self._provider_ids.index(self._base_settings.provider))
        self.config_group.add(self.provider_row)

        # Missing API key warning row
        self.api_key_warning_row = Adw.ActionRow(
            activatable=False,
            visible=False,
        )
        self.api_key_warning_row.set_use_markup(False)
        self.api_key_warning_row.set_title(_("API Key Required"))
        warn_icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        warn_icon.add_css_class("warning")
        self.api_key_warning_row.add_prefix(warn_icon)
        self.configure_key_button = Gtk.Button(
            label=_("Configure…"),
            valign=Gtk.Align.CENTER,
        )
        self.api_key_warning_row.add_suffix(self.configure_key_button)
        self.config_group.add(self.api_key_warning_row)

        # Source Language ComboRow
        self.source_lang_row = Adw.ComboRow(title=_("Source Language"))
        self.source_lang_row.set_model(
            Gtk.StringList.new([name for _code, name in self._source_choices])
        )
        self._select_choice(
            self.source_lang_row,
            self._source_choices,
            self._base_settings.source_language,
        )
        self.config_group.add(self.source_lang_row)

        # Target Language ComboRow
        self.target_lang_row = Adw.ComboRow(title=_("Target Language"))
        self.target_lang_row.set_model(
            Gtk.StringList.new([name for _code, name in self._target_choices])
        )
        self._select_choice(
            self.target_lang_row,
            self._target_choices,
            self._base_settings.target_language,
        )
        self.config_group.add(self.target_lang_row)

        # DeepL Formality ComboRow (visible only when provider == "deepl")
        self.deepl_formality_row = Adw.ComboRow(
            title=_("Formality"),
            subtitle=_("Tone preference for supported DeepL target languages"),
        )
        self.deepl_formality_row.set_model(
            Gtk.StringList.new([label for _code, label in self._formality_choices])
        )
        self._select_choice(
            self.deepl_formality_row,
            self._formality_choices,
            self._base_settings.deepl_formality,
        )
        self.config_group.add(self.deepl_formality_row)

        # Skip Comment Lines SwitchRow
        self.skip_comments_row = Adw.SwitchRow(
            title=_("Skip Comment Lines"),
            subtitle=_("Leave ASS/SSA comment lines untranslated"),
            active=bool(self._base_settings.skip_comments),
        )
        self.config_group.add(self.skip_comments_row)

        # Automatic RTL / BiDi Polish SwitchRow
        self.rtl_polish_row = Adw.SwitchRow(
            title=_("Automatic RTL / BiDi Polish"),
            subtitle=_(
                "Adjust punctuation direction and ASS RTL encoding for right-to-left languages"
            ),
            active=bool(self._base_settings.apply_rtl_polish),
        )
        self.config_group.add(self.rtl_polish_row)

        # Collapsible Context & Glossary ExpanderRow
        self.context_expander = Adw.ExpanderRow(expanded=False)
        self.context_expander.set_use_markup(False)
        self.context_expander.set_title(_("Context & Glossary"))
        self.context_expander.set_subtitle(
            _("Optional tone notes and terminology hints for AI providers")
        )

        context_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_start=12,
            margin_end=12,
            margin_top=10,
            margin_bottom=12,
        )
        instructions_label = Gtk.Label(label=_("Custom Instructions"), xalign=0)
        instructions_label.add_css_class("caption-heading")
        instructions_frame, self.custom_instructions_view = _make_text_box(
            self._base_settings.custom_instructions
        )

        glossary_label = Gtk.Label(
            label=_("Glossary (one 'term = translation' per line)"),
            xalign=0,
            margin_top=4,
        )
        glossary_label.add_css_class("caption-heading")
        glossary_frame, self.glossary_view = _make_text_box(self._base_settings.glossary)

        context_box.append(instructions_label)
        context_box.append(instructions_frame)
        context_box.append(glossary_label)
        context_box.append(glossary_frame)

        context_row = Gtk.ListBoxRow(activatable=False, selectable=False)
        context_row.set_child(context_box)
        self.context_expander.add_row(context_row)
        self.config_group.add(self.context_expander)

        content_box.append(self.config_group)

        clamp.set_child(content_box)
        scroller.set_child(clamp)
        toolbar.set_content(scroller)

        # --- Bottom action bar ---
        action_bar = Gtk.ActionBar()
        self.close_button = Gtk.Button(label=_("Close"))
        self.translate_button = Gtk.Button(
            label=_format_translate_button_label(len(self.items))
        )
        self.translate_button.add_css_class("suggested-action")
        action_bar.pack_start(self.close_button)
        action_bar.pack_end(self.translate_button)
        toolbar.add_bottom_bar(action_bar)

        self.set_child(toolbar)

    def _populate_file_status_rows(self) -> None:
        while (child := self.file_status_list.get_first_child()) is not None:
            self.file_status_list.remove(child)
        self._file_entries.clear()

        for idx, item in enumerate(self.items):
            display_name = _item_display_name(item, idx)
            row = Adw.ActionRow()
            row.set_use_markup(False)
            row.set_title(display_name)
            row.set_subtitle(_("Pending"))
            row.set_subtitle_lines(2)
            row.set_activatable(False)

            status_stack = Gtk.Stack(valign=Gtk.Align.CENTER, visible=False)
            status_icon = Gtk.Image()
            spinner = Gtk.Spinner()
            status_stack.add_named(status_icon, "icon")
            status_stack.add_named(spinner, "spinner")
            row.add_suffix(status_stack)

            self.file_status_list.append(row)
            self._file_entries.append(
                _FileStatusEntry(
                    item=item,
                    display_name=display_name,
                    row=row,
                    status_stack=status_stack,
                    status_icon=status_icon,
                    spinner=spinner,
                    status_kind="pending",
                    status_text=_("Pending"),
                )
            )

    def _connect_signals(self) -> None:
        self.provider_row.connect("notify::selected", self._on_provider_changed)
        self.source_lang_row.connect(
            "notify::selected",
            lambda *_a: self._on_config_changed(reset_retry=True),
        )
        self.target_lang_row.connect(
            "notify::selected",
            lambda *_a: self._on_config_changed(reset_retry=True),
        )
        self.deepl_formality_row.connect(
            "notify::selected",
            lambda *_a: self._on_config_changed(reset_retry=False),
        )
        self.skip_comments_row.connect(
            "notify::active",
            lambda *_a: self._on_config_changed(reset_retry=False),
        )
        self.rtl_polish_row.connect(
            "notify::active",
            lambda *_a: self._on_config_changed(reset_retry=False),
        )
        self.custom_instructions_view.get_buffer().connect(
            "changed",
            lambda *_a: self._on_config_changed(reset_retry=False),
        )
        self.glossary_view.get_buffer().connect(
            "changed",
            lambda *_a: self._on_config_changed(reset_retry=False),
        )
        self.configure_key_button.connect("clicked", self._on_configure_key_clicked)
        self.close_button.connect("clicked", self._on_close_clicked)
        self.translate_button.connect("clicked", self._on_primary_action_clicked)
        self.connect("close-attempt", self._on_close_attempt)
        self.connect("closed", self._on_dialog_closed)

    @staticmethod
    def _select_choice(
        combo: Adw.ComboRow,
        choices: list[tuple[str, str]],
        target_code: str,
    ) -> None:
        for idx, (code, _label) in enumerate(choices):
            if code == target_code:
                combo.set_selected(idx)
                return
        lower = (target_code or "").lower()
        for idx, (code, _label) in enumerate(choices):
            if code.lower() == lower:
                combo.set_selected(idx)
                return
        if choices:
            combo.set_selected(0)

    # --- Public configuration getters / setters -----------------------------

    def get_selected_provider(self) -> str:
        idx = int(self.provider_row.get_selected())
        if 0 <= idx < len(self._provider_ids):
            return self._provider_ids[idx]
        return self._provider_ids[0]

    def set_selected_provider(self, provider_id: str) -> None:
        if provider_id in self._provider_ids:
            self.provider_row.set_selected(self._provider_ids.index(provider_id))
            self._sync_provider_ui()

    def get_source_language(self) -> str:
        idx = int(self.source_lang_row.get_selected())
        if 0 <= idx < len(self._source_choices):
            return self._source_choices[idx][0]
        return "auto"

    def set_source_language(self, lang_code: str) -> None:
        if not any(code == lang_code for code, _ in self._source_choices):
            self._source_choices.append((lang_code, get_language_name(lang_code)))
            self.source_lang_row.set_model(
                Gtk.StringList.new([name for _c, name in self._source_choices])
            )
        self._select_choice(self.source_lang_row, self._source_choices, lang_code)

    def get_target_language(self) -> str:
        idx = int(self.target_lang_row.get_selected())
        if 0 <= idx < len(self._target_choices):
            return self._target_choices[idx][0]
        return "en"

    def set_target_language(self, lang_code: str) -> None:
        if not any(code == lang_code for code, _ in self._target_choices):
            self._target_choices.append((lang_code, get_language_name(lang_code)))
            self.target_lang_row.set_model(
                Gtk.StringList.new([name for _c, name in self._target_choices])
            )
        self._select_choice(self.target_lang_row, self._target_choices, lang_code)

    def get_deepl_formality(self) -> str:
        idx = int(self.deepl_formality_row.get_selected())
        if 0 <= idx < len(self._formality_choices):
            return self._formality_choices[idx][0]
        return "default"

    def set_deepl_formality(self, formality: str) -> None:
        self._select_choice(self.deepl_formality_row, self._formality_choices, formality)

    def get_custom_instructions(self) -> str:
        return _get_text_view_text(self.custom_instructions_view).strip()

    def set_custom_instructions(self, text: str) -> None:
        _set_text_view_text(self.custom_instructions_view, text)

    def get_glossary(self) -> str:
        return _get_text_view_text(self.glossary_view).strip()

    def set_glossary(self, text: str) -> None:
        _set_text_view_text(self.glossary_view, text)

    def build_settings(self) -> TranslationSettings:
        """Build a fresh :class:`TranslationSettings` from the current dialog controls."""
        data = self._base_settings.to_dict()
        data.update(
            {
                "provider": self.get_selected_provider(),
                "source_language": self.get_source_language(),
                "target_language": self.get_target_language(),
                "deepl_formality": self.get_deepl_formality(),
                "skip_comments": bool(self.skip_comments_row.get_active()),
                "apply_rtl_polish": bool(self.rtl_polish_row.get_active()),
                "custom_instructions": self.get_custom_instructions(),
                "glossary": self.get_glossary(),
            }
        )
        return TranslationSettings.from_dict(data)

    def has_required_api_key(self) -> bool:
        """Return True if the selected provider has an API key (or does not need one)."""
        active = self.build_settings()
        provider = get_provider(active.provider)
        if not provider.requires_api_key(active):
            return True
        key, _source = self._secret_store.get_api_key(active.provider)
        return bool((key or "").strip())

    def refresh_api_key_status(self) -> None:
        """Re-check API key availability and refresh warning/button state."""
        self._sync_provider_ui()

    def update_settings(
        self,
        settings: TranslationSettings,
        *,
        sync_controls: bool = False,
    ) -> None:
        """Update preserved provider settings (e.g. after returning from Preferences)."""
        if not isinstance(settings, TranslationSettings):
            return
        prev_dict = self._base_settings.to_dict()
        new_settings = TranslationSettings.from_dict(settings.to_dict())
        self._base_settings = new_settings
        if sync_controls and not self._running:
            self.set_selected_provider(self._base_settings.provider)
            self.set_source_language(self._base_settings.source_language)
            self.set_target_language(self._base_settings.target_language)
            self.set_deepl_formality(self._base_settings.deepl_formality)
            self.skip_comments_row.set_active(bool(self._base_settings.skip_comments))
            self.rtl_polish_row.set_active(bool(self._base_settings.apply_rtl_polish))
            self.set_custom_instructions(self._base_settings.custom_instructions)
            self.set_glossary(self._base_settings.glossary)
        if not self._running and new_settings.to_dict() != prev_dict:
            self._on_config_changed(reset_retry=False)
        self._sync_provider_ui()

    def is_running(self) -> bool:
        return self._running

    def get_file_status_rows(self) -> list[Adw.ActionRow]:
        """Return the per-file status :class:`Adw.ActionRow` widgets in item order."""
        return [entry.row for entry in self._file_entries]

    # --- Internal UI synchronization ----------------------------------------

    def _sync_provider_ui(self) -> None:
        active = self.build_settings()
        provider = get_provider(active.provider)

        self.deepl_formality_row.set_visible(active.provider == "deepl")

        missing_key = not self.has_required_api_key()
        self._missing_api_key = missing_key
        self.api_key_warning_row.set_visible(missing_key)
        env_var = SecretStore.env_var_name(active.provider)
        if env_var:
            warn_subtitle = _(
                "Configure an API key for {provider} in Preferences (or set {env_var})."
            ).format(provider=provider.display_name, env_var=env_var)
        else:
            warn_subtitle = _("Configure an API key for {provider} in Preferences.").format(
                provider=provider.display_name
            )
        self.api_key_warning_row.set_subtitle(warn_subtitle)

        if provider.supports_context and provider.supports_glossary:
            self.context_expander.set_subtitle(
                _("Optional tone notes and terminology hints for {provider}").format(
                    provider=provider.display_name
                )
            )
        elif provider.supports_context:
            self.context_expander.set_subtitle(
                _("Custom instructions are sent as context to {provider}").format(
                    provider=provider.display_name
                )
            )
        else:
            self.context_expander.set_subtitle(
                _("Optional tone notes and glossary (used by AI providers)")
            )

        if not self._running:
            if self._post_run_mode == "done":
                self.translate_button.set_sensitive(False)
            elif self._post_run_mode == "retry":
                self.translate_button.set_sensitive(
                    bool(self._retry_indices) and not missing_key
                )
            else:
                self.translate_button.set_sensitive(bool(self.items) and not missing_key)

    def _apply_idle_action_buttons(self) -> None:
        self.close_button.remove_css_class("suggested-action")
        self.close_button.set_label(_("Close"))
        self.close_button.set_sensitive(True)

        self.translate_button.remove_css_class("destructive-action")
        self.translate_button.add_css_class("suggested-action")
        self.translate_button.set_label(_format_translate_button_label(len(self.items)))
        self.translate_button.set_sensitive(bool(self.items) and not self._missing_api_key)

    def _apply_done_action_buttons(self) -> None:
        self.translate_button.remove_css_class("destructive-action")
        self.translate_button.remove_css_class("suggested-action")
        self.translate_button.set_label(_("Translated"))
        self.translate_button.set_sensitive(False)

        self.close_button.add_css_class("suggested-action")
        self.close_button.set_label(_("Done"))
        self.close_button.set_sensitive(True)

    def _apply_retry_action_buttons(self) -> None:
        count = len(self._retry_indices)
        has_cancelled = any(
            self._item_outcomes[i] in ("cancelled", "pending")
            for i in self._retry_indices
            if 0 <= i < len(self._item_outcomes)
        )
        if has_cancelled:
            label = _("Retry Remaining ({count})").format(count=count)
        else:
            label = _("Retry Failed ({count})").format(count=count)

        self.close_button.remove_css_class("suggested-action")
        self.close_button.set_label(_("Close"))
        self.close_button.set_sensitive(True)

        self.translate_button.remove_css_class("destructive-action")
        self.translate_button.add_css_class("suggested-action")
        self.translate_button.set_label(label)
        self.translate_button.set_sensitive(count > 0 and not self._missing_api_key)

    def _reset_post_run_state(self) -> None:
        self._post_run_mode = "idle"
        self._item_outcomes = ["pending"] * len(self.items)
        self._item_completed_cues.clear()
        self._retry_indices.clear()
        self._apply_idle_action_buttons()

    def _on_config_changed(self, *, reset_retry: bool = True) -> None:
        if self._running or self._invalidated:
            return
        if self._post_run_mode == "done" or (
            self._post_run_mode == "retry" and reset_retry
        ):
            self._reset_post_run_state()

    def _on_provider_changed(self, *_args) -> None:
        self._on_config_changed(reset_retry=False)
        self._sync_provider_ui()

    def _set_config_sensitive(self, sensitive: bool) -> None:
        for widget in (
            self.provider_row,
            self.configure_key_button,
            self.source_lang_row,
            self.target_lang_row,
            self.deepl_formality_row,
            self.skip_comments_row,
            self.rtl_polish_row,
            self.context_expander,
            self.custom_instructions_view,
            self.glossary_view,
        ):
            widget.set_sensitive(sensitive)

    def _on_configure_key_clicked(self, _button: Gtk.Button) -> None:
        if self._invalidated:
            return
        if callable(self._on_open_preferences):
            self._on_open_preferences()
        self.refresh_api_key_status()

    def _on_close_clicked(self, _button: Gtk.Button) -> None:
        if self._running:
            self.cancel()
            return
        self.close()

    def _on_close_attempt(self, _dialog: Adw.Dialog) -> None:
        if self._running:
            self.cancel()

    def cancel_and_invalidate(self) -> None:
        """Cancel any active worker and invalidate all late idle callbacks."""
        self._invalidated = True
        self._run_id += 1
        if self._cancel_event is not None:
            self._cancel_event.set()
        self._running = False
        self._cancelling = False
        self._cancel_event = None
        self._worker_thread = None
        self._on_complete = None
        self._on_open_preferences = None

    def _on_dialog_closed(self, _dialog: Adw.Dialog) -> None:
        self.cancel_and_invalidate()

    def _on_primary_action_clicked(self, _button: Gtk.Button) -> None:
        if self._invalidated:
            return
        if self._running:
            self.cancel()
        else:
            self.start_translation()

    def _schedule_idle(self, callback: Callable[..., bool], *args: Any) -> None:
        if not self._invalidated:
            GLib.idle_add(callback, *args)

    def _service_supports_kwarg(self, name: str) -> bool:
        try:
            sig = inspect.signature(self._service.translate_document)
        except (TypeError, ValueError):
            return True
        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
                return True
        return False

    @staticmethod
    def _compute_rtl_styles(
        document: Any,
        translations: dict[int, str],
        settings: TranslationSettings,
    ) -> list[str]:
        if not translations or document is None:
            return []
        if getattr(document, "format", None) not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return []
        if not is_rtl_language(settings.target_language):
            return []
        entries = list(getattr(document, "entries", ()) or ())
        styles = list(getattr(document, "styles", ()) or ())
        seen_styles: set[str] = set()
        rtl_styles: list[str] = []
        for idx in sorted(translations):
            if not 0 <= idx < len(entries):
                continue
            needed = find_styles_needing_rtl_encoding(
                translations[idx],
                entries[idx].style,
                styles,
            )
            for style_name in needed:
                if style_name not in seen_styles:
                    seen_styles.add(style_name)
                    rtl_styles.append(style_name)
        return rtl_styles

    # --- Async batch translation execution ----------------------------------

    def start_translation(self) -> bool:
        """Start translating selected (or retryable) batch items in a background thread."""
        if self._invalidated or self._running or not self.items:
            return False
        if self._post_run_mode == "done":
            return False

        self._sync_provider_ui()
        if self._missing_api_key:
            return False

        if self._post_run_mode == "retry" and self._retry_indices:
            target_indices = list(self._retry_indices)
        else:
            target_indices = list(range(len(self.items)))
            self._item_outcomes = ["pending"] * len(self.items)
            self._item_completed_cues.clear()
            self._retry_indices.clear()

        completed_cues_snapshot = {
            idx: set(self._item_completed_cues.get(idx, ()))
            for idx in target_indices
            if self._item_completed_cues.get(idx)
        }

        active_settings = self.build_settings()
        self._running = True
        self._cancelling = False
        self._run_id += 1
        run_id = self._run_id
        cancel_event = threading.Event()
        self._cancel_event = cancel_event

        self.set_can_close(False)
        self._set_config_sensitive(False)
        self.close_button.remove_css_class("suggested-action")
        self.close_button.set_label(_("Close"))
        self.close_button.set_sensitive(False)

        self.translate_button.remove_css_class("suggested-action")
        self.translate_button.add_css_class("destructive-action")
        self.translate_button.set_label(_("Cancel"))
        self.translate_button.set_sensitive(True)

        self.progress_section.set_visible(True)
        self.progress_bar.set_fraction(0.0)
        file_word = _("file") if len(target_indices) == 1 else _("files")
        self.status_label.set_text(
            _("Translating {count} {file_word}…").format(
                count=len(target_indices), file_word=file_word
            )
        )
        for idx in target_indices:
            self._apply_file_row_status(idx, "pending", _("Pending"))

        worker = threading.Thread(
            target=self._run_worker,
            args=(
                run_id,
                active_settings,
                cancel_event,
                target_indices,
                completed_cues_snapshot,
            ),
            name="gsub-batch-translate",
            daemon=True,
        )
        self._worker_thread = worker
        worker.start()
        return True

    def cancel(self) -> None:
        """Request clean cancellation of the active translation run."""
        if not self._running or self._cancel_event is None:
            return
        self._cancelling = True
        if not self._cancel_event.is_set():
            self._cancel_event.set()
        self.translate_button.set_sensitive(False)
        self.translate_button.set_label(_("Cancelling…"))
        self.status_label.set_text(_("Cancelling after current step…"))

    def _run_worker(
        self,
        run_id: int,
        active_settings: TranslationSettings,
        cancel_event: threading.Event,
        target_indices: list[int],
        completed_cues_snapshot: dict[int, set[int]],
    ) -> None:
        total_files = len(target_indices)
        collected_results: list[tuple[Any, dict[int, str], list[str]]] = []
        file_errors: dict[str, str] = {}
        run_outcomes: dict[int, str] = {}
        run_completed_cues: dict[int, set[int]] = {}
        succeeded_files = 0
        failed_files = 0
        cancelled_files = 0
        skipped_files = 0
        total_translated_cues = 0
        total_failed_cues = 0
        total_skipped_cues = 0
        was_cancelled = False

        supports_on_batch_done = self._service_supports_kwarg("on_batch_done")
        supports_indices = self._service_supports_kwarg("indices")

        for run_pos, file_idx in enumerate(target_indices):
            item = self.items[file_idx]
            display_name = self._file_entries[file_idx].display_name

            if cancel_event.is_set():
                was_cancelled = True
                for rem_idx in target_indices[run_pos:]:
                    cancelled_files += 1
                    run_outcomes[rem_idx] = "cancelled"
                    self._schedule_idle(
                        self._on_file_status_update,
                        run_id,
                        rem_idx,
                        "cancelled",
                        _("Cancelled"),
                    )
                break

            self._schedule_idle(
                self._on_file_status_update,
                run_id,
                file_idx,
                "translating",
                _("Translating…"),
            )
            self._schedule_idle(
                self._on_overall_progress,
                run_id,
                run_pos / total_files,
                _("File {current} of {total}: {name} — Translating…").format(
                    current=run_pos + 1,
                    total=total_files,
                    name=display_name,
                ),
            )

            def _make_progress_cb(
                pos: int = run_pos,
                f_idx: int = file_idx,
                file_name: str = display_name,
            ) -> Callable[[TranslationProgress], None]:
                def _on_progress(progress: TranslationProgress) -> None:
                    if progress.total > 0:
                        done = min(progress.total, progress.completed + progress.failed)
                        file_frac = min(1.0, done / progress.total)
                        row_msg = _("Translating… ({done}/{total})").format(
                            done=done,
                            total=progress.total,
                        )
                    else:
                        file_frac = 1.0
                        row_msg = _("Translating…")
                    overall_frac = min(1.0, (pos + file_frac) / total_files)
                    step_msg = progress.message or _("Translating…")
                    overall_msg = _("File {current} of {total}: {name} — {step}").format(
                        current=pos + 1,
                        total=total_files,
                        name=file_name,
                        step=step_msg,
                    )
                    self._schedule_idle(
                        self._on_file_status_update,
                        run_id,
                        f_idx,
                        "translating",
                        row_msg,
                    )
                    self._schedule_idle(
                        self._on_overall_progress,
                        run_id,
                        overall_frac,
                        overall_msg,
                    )

                return _on_progress

            partial_translations: dict[int, str] = {}
            partial_errors: dict[int, str] = {}

            def _on_batch_done(
                batch_translations: dict[int, str],
                batch_errors: dict[int, str],
                _acc_t: dict[int, str] = partial_translations,
                _acc_e: dict[int, str] = partial_errors,
            ) -> None:
                if batch_translations:
                    _acc_t.update(batch_translations)
                if batch_errors:
                    _acc_e.update(batch_errors)

            call_kwargs: dict[str, Any] = {
                "secret_store": self._secret_store,
                "cancel_event": cancel_event,
                "on_progress": _make_progress_cb(),
            }
            if supports_on_batch_done:
                call_kwargs["on_batch_done"] = _on_batch_done

            already_done = completed_cues_snapshot.get(file_idx)
            if already_done and supports_indices:
                doc = getattr(item, "document", None)
                entries = getattr(doc, "entries", None) if doc is not None else None
                entry_count = len(entries) if entries is not None else 0
                call_kwargs["indices"] = [
                    i for i in range(entry_count) if i not in already_done
                ]

            try:
                result: TranslationRunResult = self._service.translate_document(
                    item.document,
                    active_settings,
                    **call_kwargs,
                )
            except TranslationCancelledError:
                was_cancelled = True
                cancelled_files += 1
                run_outcomes[file_idx] = "cancelled"
                if partial_translations:
                    rtl_styles = self._compute_rtl_styles(
                        item.document, partial_translations, active_settings
                    )
                    collected_results.append(
                        (item, dict(partial_translations), rtl_styles)
                    )
                    total_translated_cues += len(partial_translations)
                    run_completed_cues[file_idx] = set(partial_translations.keys())
                    cue_word = (
                        _("cue") if len(partial_translations) == 1 else _("cues")
                    )
                    cancel_text = _("Cancelled ({count} {cue_word} translated)").format(
                        count=len(partial_translations),
                        cue_word=cue_word,
                    )
                else:
                    cancel_text = _("Cancelled")
                if partial_errors:
                    total_failed_cues += len(partial_errors)
                self._schedule_idle(
                    self._on_file_status_update,
                    run_id,
                    file_idx,
                    "cancelled",
                    cancel_text,
                )
                for rem_idx in target_indices[run_pos + 1 :]:
                    cancelled_files += 1
                    run_outcomes[rem_idx] = "cancelled"
                    self._schedule_idle(
                        self._on_file_status_update,
                        run_id,
                        rem_idx,
                        "cancelled",
                        _("Cancelled"),
                    )
                break
            except AuthError as exc:
                err_msg = str(exc).strip() or _("Authentication failed")
                failed_files += 1
                file_errors[display_name] = err_msg
                run_outcomes[file_idx] = "failed"
                if partial_translations:
                    rtl_styles = self._compute_rtl_styles(
                        item.document, partial_translations, active_settings
                    )
                    collected_results.append(
                        (item, dict(partial_translations), rtl_styles)
                    )
                    total_translated_cues += len(partial_translations)
                    run_completed_cues[file_idx] = set(partial_translations.keys())
                    cue_word = (
                        _("cue") if len(partial_translations) == 1 else _("cues")
                    )
                    row_err_text = _(
                        "Failed: {error} ({count} {cue_word} translated)"
                    ).format(
                        error=err_msg,
                        count=len(partial_translations),
                        cue_word=cue_word,
                    )
                else:
                    row_err_text = _("Failed: {error}").format(error=err_msg)
                if partial_errors:
                    total_failed_cues += len(partial_errors)
                self._schedule_idle(
                    self._on_file_status_update,
                    run_id,
                    file_idx,
                    "failed",
                    row_err_text,
                )
                for rem_idx in target_indices[run_pos + 1 :]:
                    rem_name = self._file_entries[rem_idx].display_name
                    failed_files += 1
                    file_errors[rem_name] = err_msg
                    run_outcomes[rem_idx] = "failed"
                    self._schedule_idle(
                        self._on_file_status_update,
                        run_id,
                        rem_idx,
                        "failed",
                        _("Failed: {error}").format(error=err_msg),
                    )
                self._schedule_idle(
                    self._on_overall_progress,
                    run_id,
                    1.0,
                    _("Stopped — authentication error: {error}").format(error=err_msg),
                )
                break
            except Exception as exc:
                err_msg = str(exc).strip() or exc.__class__.__name__
                failed_files += 1
                file_errors[display_name] = err_msg
                run_outcomes[file_idx] = "failed"
                if partial_translations:
                    rtl_styles = self._compute_rtl_styles(
                        item.document, partial_translations, active_settings
                    )
                    collected_results.append(
                        (item, dict(partial_translations), rtl_styles)
                    )
                    total_translated_cues += len(partial_translations)
                    run_completed_cues[file_idx] = set(partial_translations.keys())
                    cue_word = (
                        _("cue") if len(partial_translations) == 1 else _("cues")
                    )
                    row_err_text = _(
                        "Failed: {error} ({count} {cue_word} translated)"
                    ).format(
                        error=err_msg,
                        count=len(partial_translations),
                        cue_word=cue_word,
                    )
                else:
                    row_err_text = _("Failed: {error}").format(error=err_msg)
                if partial_errors:
                    total_failed_cues += len(partial_errors)
                self._schedule_idle(
                    self._on_file_status_update,
                    run_id,
                    file_idx,
                    "failed",
                    row_err_text,
                )
                self._schedule_idle(
                    self._on_overall_progress,
                    run_id,
                    (run_pos + 1) / total_files,
                    _("File {current} of {total}: {name} — Failed").format(
                        current=run_pos + 1,
                        total=total_files,
                        name=display_name,
                    ),
                )
                continue

            translated_count = len(result.translations)
            error_count = len(result.errors)
            skipped_count = len(result.skipped)
            total_translated_cues += translated_count
            total_failed_cues += error_count
            total_skipped_cues += skipped_count

            if result.translations:
                collected_results.append(
                    (item, dict(result.translations), list(result.rtl_style_names))
                )
                run_completed_cues[file_idx] = set(result.translations.keys())

            cumulative_translated = (
                len(already_done | set(result.translations.keys()))
                if already_done
                else translated_count
            )

            if result.cancelled:
                was_cancelled = True
                cancelled_files += 1
                run_outcomes[file_idx] = "cancelled"
                if cumulative_translated > 0:
                    cue_word = _("cue") if cumulative_translated == 1 else _("cues")
                    cancel_text = _("Cancelled ({count} {cue_word} translated)").format(
                        count=cumulative_translated,
                        cue_word=cue_word,
                    )
                else:
                    cancel_text = _("Cancelled")
                self._schedule_idle(
                    self._on_file_status_update,
                    run_id,
                    file_idx,
                    "cancelled",
                    cancel_text,
                )
                for rem_idx in target_indices[run_pos + 1 :]:
                    cancelled_files += 1
                    run_outcomes[rem_idx] = "cancelled"
                    self._schedule_idle(
                        self._on_file_status_update,
                        run_id,
                        rem_idx,
                        "cancelled",
                        _("Cancelled"),
                    )
                break

            if error_count > 0 and translated_count == 0 and not already_done:
                first_error = next(iter(result.errors.values()))
                failed_files += 1
                file_errors[display_name] = first_error
                run_outcomes[file_idx] = "failed"
                self._schedule_idle(
                    self._on_file_status_update,
                    run_id,
                    file_idx,
                    "failed",
                    _("Failed: {error}").format(error=first_error),
                )
            elif error_count > 0:
                first_error = next(iter(result.errors.values()))
                succeeded_files += 1
                file_errors[display_name] = first_error
                run_outcomes[file_idx] = "partial"
                self._schedule_idle(
                    self._on_file_status_update,
                    run_id,
                    file_idx,
                    "partial",
                    _format_cue_count_status(cumulative_translated, failed=error_count),
                )
            elif cumulative_translated > 0:
                succeeded_files += 1
                run_outcomes[file_idx] = "translated"
                self._schedule_idle(
                    self._on_file_status_update,
                    run_id,
                    file_idx,
                    "translated",
                    _format_cue_count_status(cumulative_translated),
                )
            else:
                skipped_files += 1
                run_outcomes[file_idx] = "skipped"
                self._schedule_idle(
                    self._on_file_status_update,
                    run_id,
                    file_idx,
                    "skipped",
                    _("Translated 0 cues"),
                )

            self._schedule_idle(
                self._on_overall_progress,
                run_id,
                (run_pos + 1) / total_files,
                _("Completed {current} of {total} files").format(
                    current=run_pos + 1,
                    total=total_files,
                ),
            )

        summary: dict[str, Any] = {
            "total_files": total_files,
            "succeeded_files": succeeded_files,
            "failed_files": failed_files,
            "cancelled_files": cancelled_files,
            "skipped_files": skipped_files,
            "translated_files": len(collected_results),
            "translated_cues": total_translated_cues,
            "failed_cues": total_failed_cues,
            "skipped_cues": total_skipped_cues,
            "cancelled": was_cancelled,
            "errors": file_errors,
            "provider": active_settings.provider,
            "source_language": active_settings.source_language,
            "target_language": active_settings.target_language,
        }
        self._schedule_idle(
            self._on_worker_finished,
            run_id,
            collected_results,
            active_settings,
            summary,
            run_outcomes,
            run_completed_cues,
        )

    def _apply_file_row_status(self, index: int, kind: str, text: str) -> None:
        if not 0 <= index < len(self._file_entries):
            return
        entry = self._file_entries[index]
        entry.status_kind = kind
        entry.status_text = text
        entry.row.set_subtitle(text)

        for css in _STATUS_ICON_CLASSES:
            entry.status_icon.remove_css_class(css)

        if kind == "translating":
            entry.spinner.start()
            entry.status_stack.set_visible_child_name("spinner")
            entry.status_stack.set_visible(True)
        elif kind == "translated":
            entry.spinner.stop()
            entry.status_icon.set_from_icon_name("object-select-symbolic")
            entry.status_icon.add_css_class("success")
            entry.status_stack.set_visible_child_name("icon")
            entry.status_stack.set_visible(True)
        elif kind in ("partial", "skipped"):
            entry.spinner.stop()
            entry.status_icon.set_from_icon_name("dialog-warning-symbolic")
            entry.status_icon.add_css_class("warning")
            entry.status_stack.set_visible_child_name("icon")
            entry.status_stack.set_visible(True)
        elif kind == "failed":
            entry.spinner.stop()
            entry.status_icon.set_from_icon_name("dialog-error-symbolic")
            entry.status_icon.add_css_class("error")
            entry.status_stack.set_visible_child_name("icon")
            entry.status_stack.set_visible(True)
        elif kind == "cancelled":
            entry.spinner.stop()
            entry.status_icon.set_from_icon_name("process-stop-symbolic")
            entry.status_icon.add_css_class("dim-label")
            entry.status_stack.set_visible_child_name("icon")
            entry.status_stack.set_visible(True)
        else:
            entry.spinner.stop()
            entry.status_stack.set_visible(False)

    def _on_file_status_update(
        self,
        run_id: int,
        index: int,
        kind: str,
        text: str,
    ) -> bool:
        if self._invalidated or run_id != self._run_id:
            return GLib.SOURCE_REMOVE
        self._apply_file_row_status(index, kind, text)
        return GLib.SOURCE_REMOVE

    def _on_overall_progress(
        self,
        run_id: int,
        fraction: float,
        message: str,
    ) -> bool:
        if self._invalidated or run_id != self._run_id:
            return GLib.SOURCE_REMOVE
        if self._cancelling or (
            self._cancel_event is not None and self._cancel_event.is_set()
        ):
            return GLib.SOURCE_REMOVE
        self.progress_bar.set_fraction(max(0.0, min(1.0, float(fraction))))
        self.status_label.set_text(message)
        return GLib.SOURCE_REMOVE

    def _on_worker_finished(
        self,
        run_id: int,
        collected_results: list[tuple[Any, dict[int, str], list[str]]],
        active_settings: TranslationSettings,
        summary: dict[str, Any],
        run_outcomes: Optional[dict[int, str]] = None,
        run_completed_cues: Optional[dict[int, set[int]]] = None,
    ) -> bool:
        if self._invalidated or run_id != self._run_id:
            return GLib.SOURCE_REMOVE

        self._running = False
        self._cancelling = False
        self._cancel_event = None
        self._worker_thread = None

        self.set_can_close(True)
        self._set_config_sensitive(True)

        if run_outcomes:
            for idx, outcome in run_outcomes.items():
                if 0 <= idx < len(self._item_outcomes):
                    self._item_outcomes[idx] = outcome
        if run_completed_cues:
            for idx, cues in run_completed_cues.items():
                self._item_completed_cues.setdefault(idx, set()).update(cues)

        self._retry_indices = [
            idx
            for idx, outcome in enumerate(self._item_outcomes)
            if outcome in ("failed", "partial", "cancelled", "pending")
        ]

        if not self._retry_indices:
            self._post_run_mode = "done"
            self._apply_done_action_buttons()
        else:
            self._post_run_mode = "retry"
            self._apply_retry_action_buttons()

        self._sync_provider_ui()

        total_files = summary["total_files"]
        translated_files = summary["translated_files"]
        translated_cues = summary["translated_cues"]
        failed_files = summary["failed_files"]
        failed_cues = summary.get("failed_cues", 0)
        cue_word = _("cue") if translated_cues == 1 else _("cues")

        if summary["cancelled"]:
            frac = (translated_files / total_files) if total_files > 0 else 0.0
            self.progress_bar.set_fraction(max(0.0, min(1.0, frac)))
            if translated_files > 0:
                self.status_label.set_text(
                    _("Cancelled — translated {done} of {total} files ({cues} {cue_word})").format(
                        done=translated_files,
                        total=total_files,
                        cues=translated_cues,
                        cue_word=cue_word,
                    )
                )
            else:
                self.status_label.set_text(_("Translation cancelled"))
        else:
            self.progress_bar.set_fraction(1.0)
            if failed_files > 0 and translated_files > 0:
                self.status_label.set_text(
                    _(
                        "Completed with errors — {ok} translated ({cues} {cue_word}), {err} failed"
                    ).format(
                        ok=translated_files,
                        cues=translated_cues,
                        cue_word=cue_word,
                        err=failed_files,
                    )
                )
            elif failed_files > 0 and translated_files == 0:
                self.status_label.set_text(
                    _("Translation failed for {err} of {total} files").format(
                        err=failed_files,
                        total=total_files,
                    )
                )
            elif failed_cues > 0:
                err_cue_word = _("cue") if failed_cues == 1 else _("cues")
                self.status_label.set_text(
                    _(
                        "Completed with errors — {cues} {cue_word} translated, {err} {err_cue_word} failed"
                    ).format(
                        cues=translated_cues,
                        cue_word=cue_word,
                        err=failed_cues,
                        err_cue_word=err_cue_word,
                    )
                )
            else:
                file_word = _("file") if translated_files == 1 else _("files")
                self.status_label.set_text(
                    _("Translated {count} {file_word} ({cues} {cue_word})").format(
                        count=translated_files,
                        file_word=file_word,
                        cues=translated_cues,
                        cue_word=cue_word,
                    )
                )

        command = BatchTranslateCommand(collected_results)
        self._last_summary = summary
        self._last_command = command

        if callable(self._on_complete):
            self._on_complete(command, active_settings, summary)

        return GLib.SOURCE_REMOVE
