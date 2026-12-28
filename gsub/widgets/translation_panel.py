"""Persistent non-modal subtitle translation panel alongside the editor."""

from __future__ import annotations

import copy
import threading
import weakref
from typing import Callable, Iterable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gdk, GLib, GObject, Gtk, Pango

from gsub.bidi import detect_text_direction
from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat
from gsub.parsers.ass_tags import strip_override_blocks
from gsub.parsers.ass_validator import find_styles_needing_rtl_encoding
from gsub.resources import get_translator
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
    get_language_name,
    is_rtl_language,
)
from gsub.translation.providers import get_provider
from gsub.translation.secrets import SecretStore
from gsub.translation.service import TranslationService, TranslationSession

_ = get_translator()

_ASS_FORMATS = (SubtitleFormat.ASS, SubtitleFormat.SSA)

_SCOPES: tuple[tuple[str, str], ...] = (
    ("all", _("All Subtitles")),
    ("selected", _("Selected Subtitles")),
    ("untranslated", _("Untranslated Only")),
    ("failed", _("Failed Only")),
)

_FILTERS: tuple[tuple[Optional[CueStatus], str], ...] = (
    (None, _("All")),
    (CueStatus.UNTRANSLATED, _("Untranslated")),
    (CueStatus.TRANSLATED, _("Translated")),
    (CueStatus.EDITED, _("Edited")),
    (CueStatus.FAILED, _("Failed")),
    (CueStatus.SKIPPED, _("Skipped")),
)

_DEEPL_FORMALITY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("default", _("Default")),
    ("more", _("More Formal")),
    ("less", _("Less Formal")),
    ("prefer_more", _("Prefer Formal")),
    ("prefer_less", _("Prefer Informal")),
)

_STATUS_PILL_META: dict[CueStatus, tuple[str, Optional[str]]] = {
    CueStatus.UNTRANSLATED: (_("Untranslated"), None),
    CueStatus.TRANSLATED: (_("Translated"), "translated"),
    CueStatus.EDITED: (_("Edited"), "edited"),
    CueStatus.FAILED: (_("Failed"), "failed"),
    CueStatus.SKIPPED: (_("Skipped"), "skipped"),
}


def compute_target_indices(
    document: Optional[SubtitleDocument],
    session: Optional[TranslationSession],
    scope: str,
    selected_indices: Optional[Iterable[int]] = None,
) -> list[int]:
    """Compute sorted 0-based cue indices targeted by a translation ``scope``.

    Supported scopes:
    - ``"all"``: every cue in ``document``
    - ``"selected"``: unique valid indices from ``selected_indices``
    - ``"untranslated"``: cues whose session status is ``CueStatus.UNTRANSLATED``
    - ``"failed"``: cues whose session status is ``CueStatus.FAILED``
    """
    if document is None or not document.entries:
        return []

    entries = document.entries
    count = len(entries)

    if scope == "selected":
        if not selected_indices:
            return []
        return sorted({idx for idx in selected_indices if isinstance(idx, int) and 0 <= idx < count})

    if scope == "untranslated":
        if session is None:
            return list(range(count))
        return [
            idx
            for idx, entry in enumerate(entries)
            if session.get_status(entry) == CueStatus.UNTRANSLATED
        ]

    if scope == "failed":
        if session is None:
            return []
        return [
            idx
            for idx, entry in enumerate(entries)
            if session.get_status(entry) == CueStatus.FAILED
        ]

    return list(range(count))


def _format_cue_snippet(text: str, fmt: SubtitleFormat, max_chars: int = 240) -> str:
    """Return a clean single-line preview snippet for a subtitle cue."""
    if not text:
        return ""
    clean = text
    if fmt in _ASS_FORMATS:
        clean = strip_override_blocks(clean)
        clean = clean.replace(r"\N", " ").replace(r"\n", " ").replace(r"\h", " ")
    clean = " ".join(clean.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").split())
    if len(clean) > max_chars:
        return clean[: max_chars - 1].rstrip() + "…"
    return clean


def _apply_bidi_direction(label: Gtk.Label, raw_text: str, fmt: SubtitleFormat) -> None:
    """Apply BiDi text direction to ``label`` based on ``raw_text``."""
    direction = detect_text_direction(raw_text, fmt)
    if direction == "rtl":
        label.set_direction(Gtk.TextDirection.RTL)
    elif direction == "ltr":
        label.set_direction(Gtk.TextDirection.LTR)
    else:
        label.set_direction(Gtk.TextDirection.NONE)


def _make_ellipsized_dropdown(
    labels: list[str],
    *,
    tooltip: Optional[str] = None,
    enable_search: bool = False,
) -> Gtk.DropDown:
    """Create a ``Gtk.DropDown`` whose closed button ellipsizes long items cleanly."""
    model = Gtk.StringList.new(labels)
    dropdown = Gtk.DropDown(model=model, hexpand=True)
    if tooltip:
        dropdown.set_tooltip_text(tooltip)

    button_factory = Gtk.SignalListItemFactory()
    button_factory.connect(
        "setup",
        lambda _f, item: item.set_child(
            Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        ),
    )
    button_factory.connect(
        "bind",
        lambda _f, item: item.get_child().set_text(
            item.get_item().get_string() if item.get_item() is not None else ""
        ),
    )
    dropdown.set_factory(button_factory)

    list_factory = Gtk.SignalListItemFactory()
    list_factory.connect(
        "setup",
        lambda _f, item: item.set_child(Gtk.Label(xalign=0)),
    )
    list_factory.connect(
        "bind",
        lambda _f, item: item.get_child().set_text(
            item.get_item().get_string() if item.get_item() is not None else ""
        ),
    )
    dropdown.set_list_factory(list_factory)

    if enable_search:
        dropdown.set_enable_search(True)
        dropdown.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))

    return dropdown


class TranslationPanel(Gtk.Box):
    """Non-modal left-pane subtitle translation and review widget.

    All document mutations are routed through ``on_apply_translations`` (one
    atomic undoable batch per translation run) and ``on_revert_cue``.
    """

    __gsignals__ = {"closed": (GObject.SignalFlags.RUN_FIRST, None, ())}
    RENDER_LIMIT = 200
    SETTINGS_DEBOUNCE_MS = 350

    def __init__(
        self,
        parent_window,
        document: Optional[SubtitleDocument],
        session: Optional[TranslationSession],
        settings: Optional[TranslationSettings],
        *,
        secret_store: Optional[SecretStore] = None,
        service: Optional[TranslationService] = None,
        on_select: Optional[Callable[[int], None]] = None,
        on_selection_changed: Optional[Callable[[list[int]], None]] = None,
        on_apply_translations: Optional[Callable[[dict[int, str], list[str], str], None]] = None,
        on_revert_cue: Optional[Callable[[int], None]] = None,
        on_settings_changed: Optional[Callable[[TranslationSettings], None]] = None,
        on_open_preferences: Optional[Callable[[], None]] = None,
        on_export_translated: Optional[Callable[[], None]] = None,
        on_load_reference: Optional[Callable[[], None]] = None,
        on_clear_reference: Optional[Callable[[], None]] = None,
        on_before_action: Optional[Callable[[], None]] = None,
        on_session_changed: Optional[Callable[[], None]] = None,
        on_run_finished: Optional[Callable[[TranslationRunResult], None]] = None,
        on_busy_changed: Optional[Callable[[bool], None]] = None,
        on_toggle_reference: Optional[Callable[[bool], None]] = None,
        on_close: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.parent_window = parent_window
        self.document = document
        self.session = session if session is not None else TranslationSession()
        self.settings = (
            TranslationSettings.from_dict(settings.to_dict())
            if isinstance(settings, TranslationSettings)
            else TranslationSettings.from_dict(settings)
        )
        self.secret_store = secret_store if secret_store is not None else SecretStore()
        self.service = (
            service
            if service is not None
            else TranslationService(secret_store=self.secret_store)
        )

        self.on_select = on_select
        self.on_selection_changed = on_selection_changed
        self.on_apply_translations = on_apply_translations
        self.on_revert_cue = on_revert_cue
        self.on_settings_changed = on_settings_changed
        self.on_open_preferences = on_open_preferences
        self.on_export_translated = on_export_translated
        self.on_load_reference = on_load_reference
        self.on_clear_reference = on_clear_reference
        self.on_before_action = on_before_action
        self.on_session_changed = on_session_changed
        self.on_run_finished = on_run_finished
        self.on_busy_changed = on_busy_changed
        self.on_toggle_reference = on_toggle_reference
        self.on_close = on_close

        self._provider_ids = list(PROVIDER_ORDER)
        self._source_codes = [code for code, _name in SOURCE_LANGUAGES]
        self._target_codes = [code for code, _name in LANGUAGES]
        self._scope_ids = [code for code, _label in _SCOPES]
        self._formality_ids = [code for code, _label in _DEEPL_FORMALITY_OPTIONS]

        self._selected_indices: list[int] = []
        self._selected_indices_set: set[int] = set()
        self._last_checked_index: Optional[int] = None
        self._shift_click_index: Optional[int] = None
        self._syncing_checkboxes: bool = False
        self._filtered_indices: list[int] = []
        self._filter_status: Optional[CueStatus] = None
        self._current_index: Optional[int] = None
        self._rows: list[Gtk.ListBoxRow] = []
        self._rows_by_index: dict[int, Gtk.ListBoxRow] = {}
        self._show_more_row: Optional[Adw.ActionRow] = None
        self._rendered_limit: int = self.RENDER_LIMIT
        self._last_accent_row: Optional[Gtk.ListBoxRow] = None

        self._updating_settings: bool = False
        self._syncing_reference_toggle: bool = False
        self._applying: bool = False
        self._destroyed: bool = False
        self._settings_debounce_id: int = 0
        self._parent_signal_ids: list[int] = []
        self._running: bool = False
        self._cancelling: bool = False
        self._cancel_event: Optional[threading.Event] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._active_run_id: int = 0

        self.add_css_class("background")
        self.connect("destroy", TranslationPanel._on_destroy)
        self.connect("unrealize", TranslationPanel._on_destroy)
        if isinstance(parent_window, Gtk.Window):
            panel_ref = weakref.ref(self)

            def _on_parent_teardown(*_args) -> None:
                panel = panel_ref()
                if panel is not None:
                    panel._on_destroy()

            for sig_name in ("destroy", "unrealize"):
                self._parent_signal_ids.append(
                    parent_window.connect(sig_name, _on_parent_teardown)
                )
        self._build_ui()
        self._apply_settings_to_widgets()
        self.refresh()

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def is_running(self) -> bool:
        """Return True while a background translation job is running."""
        return self._running

    @property
    def selected_scope(self) -> str:
        """Return the currently selected translation scope code."""
        idx = self.scope_dropdown.get_selected()
        if 0 <= idx < len(self._scope_ids):
            return self._scope_ids[idx]
        return "all"

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        # 1. Header row (matches QualityPanel geometry & styling)
        header = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            margin_start=12,
            margin_end=6,
            margin_top=6,
            margin_bottom=6,
        )
        title = Gtk.Label(label=_("Translate Subtitles"), xalign=0, hexpand=True)
        title.add_css_class("heading")
        header.append(title)

        self.toggle_reference_button = Gtk.ToggleButton(
            icon_name="view-reveal-symbolic",
            tooltip_text=_("Show / Hide Original Reference (Ctrl+Alt+R)"),
            focus_on_click=False,
        )
        self.toggle_reference_button.add_css_class("flat")
        self.toggle_reference_button.update_property(
            [Gtk.AccessibleProperty.LABEL], [_("Show / Hide Original Reference")]
        )
        if callable(self.on_toggle_reference):
            self.toggle_reference_button.connect(
                "toggled", self._on_toggle_reference_toggled
            )
        else:
            self.toggle_reference_button.set_action_name("win.toggle-reference")
        header.append(self.toggle_reference_button)

        self.preferences_button = Gtk.Button(
            icon_name="emblem-system-symbolic",
            tooltip_text=_("Translation Preferences…"),
            focus_on_click=False,
        )
        self.preferences_button.add_css_class("flat")
        self.preferences_button.connect("clicked", self._on_open_preferences_clicked)
        header.append(self.preferences_button)

        self.close_button = Gtk.Button(
            icon_name="window-close-symbolic",
            tooltip_text=_("Close translation panel"),
            focus_on_click=False,
        )
        self.close_button.add_css_class("flat")
        self.close_button.connect("clicked", lambda _b: self.close())
        header.append(self.close_button)
        self.append(header)

        # 2. Scrolled body
        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vexpand=True,
            min_content_height=180,
        )
        self.append(scrolled)

        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=10,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        scrolled.set_child(content)

        # Provider row
        provider_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        provider_label = Gtk.Label(label=_("Provider"), xalign=0)
        provider_label.add_css_class("dim-label")
        provider_row.append(provider_label)
        provider_names = [get_provider(pid).display_name for pid in self._provider_ids]
        self.provider_dropdown = _make_ellipsized_dropdown(
            provider_names,
            tooltip=_("Translation provider"),
        )
        self.provider_dropdown.connect("notify::selected", self._on_provider_changed)
        provider_row.append(self.provider_dropdown)
        content.append(provider_row)

        # Missing API key notice banner
        self.api_key_notice = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            visible=False,
        )
        self.api_key_notice.add_css_class("card")
        notice_inner = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            margin_top=8,
            margin_bottom=8,
            margin_start=10,
            margin_end=10,
            hexpand=True,
        )
        warn_icon = Gtk.Image(icon_name="dialog-warning-symbolic")
        warn_icon.add_css_class("warning")
        notice_inner.append(warn_icon)

        self.api_key_notice_label = Gtk.Label(xalign=0, wrap=True, hexpand=True)
        self.api_key_notice_label.add_css_class("dim-label")
        self.api_key_notice_label.add_css_class("caption")
        notice_inner.append(self.api_key_notice_label)

        self.configure_key_button = Gtk.Button(
            label=_("Configure Key…"),
            valign=Gtk.Align.CENTER,
            focus_on_click=False,
        )
        self.configure_key_button.add_css_class("pill")
        self.configure_key_button.connect("clicked", self._on_open_preferences_clicked)
        notice_inner.append(self.configure_key_button)
        self.api_key_notice.append(notice_inner)
        content.append(self.api_key_notice)

        # Languages row: Source, Swap, Target
        lang_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.source_lang_dropdown = _make_ellipsized_dropdown(
            [
                _("Auto-detect") if code == "auto" else name
                for code, name in SOURCE_LANGUAGES
            ],
            tooltip=_("Source language"),
            enable_search=True,
        )
        self.source_lang_dropdown.connect("notify::selected", self._on_language_changed)
        lang_row.append(self.source_lang_dropdown)

        self.swap_languages_button = Gtk.Button(
            icon_name="object-flip-horizontal-symbolic",
            tooltip_text=_("Swap source and target languages"),
            focus_on_click=False,
        )
        self.swap_languages_button.add_css_class("flat")
        self.swap_languages_button.connect("clicked", self._on_swap_languages)
        lang_row.append(self.swap_languages_button)

        self.target_lang_dropdown = _make_ellipsized_dropdown(
            [name for _code, name in LANGUAGES],
            tooltip=_("Target language"),
            enable_search=True,
        )
        self.target_lang_dropdown.connect("notify::selected", self._on_language_changed)
        lang_row.append(self.target_lang_dropdown)
        content.append(lang_row)

        # Scope row
        scope_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        scope_label = Gtk.Label(label=_("Scope"), xalign=0)
        scope_label.add_css_class("dim-label")
        scope_row.append(scope_label)
        self.scope_dropdown = _make_ellipsized_dropdown(
            [label for _code, label in _SCOPES],
            tooltip=_("Subtitles to translate"),
        )
        self.scope_dropdown.connect("notify::selected", self._on_scope_changed)
        scope_row.append(self.scope_dropdown)
        content.append(scope_row)

        # Collapsible Options & Context expander
        self.options_expander = Gtk.Expander(label=_("Options & Context"))
        options_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=6,
        )

        instructions_label = Gtk.Label(
            label=_("Context & Instructions (e.g. tone, show genre)"),
            xalign=0,
            wrap=True,
        )
        instructions_label.add_css_class("caption")
        instructions_label.add_css_class("dim-label")
        options_box.append(instructions_label)

        self.instructions_textview = Gtk.TextView(
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            top_margin=6,
            bottom_margin=6,
            left_margin=8,
            right_margin=8,
        )
        self.instructions_textview.get_buffer().connect(
            "changed", self._on_text_settings_changed
        )
        instructions_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            min_content_height=56,
            max_content_height=96,
            propagate_natural_height=True,
        )
        instructions_scroll.set_child(self.instructions_textview)
        instructions_frame = Gtk.Frame()
        instructions_frame.set_child(instructions_scroll)
        options_box.append(instructions_frame)

        glossary_label = Gtk.Label(
            label=_("Glossary (one 'source = target' per line)"),
            xalign=0,
            wrap=True,
        )
        glossary_label.add_css_class("caption")
        glossary_label.add_css_class("dim-label")
        options_box.append(glossary_label)

        self.glossary_textview = Gtk.TextView(
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            top_margin=6,
            bottom_margin=6,
            left_margin=8,
            right_margin=8,
        )
        self.glossary_textview.get_buffer().connect(
            "changed", self._on_text_settings_changed
        )
        glossary_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            min_content_height=56,
            max_content_height=96,
            propagate_natural_height=True,
        )
        glossary_scroll.set_child(self.glossary_textview)
        glossary_frame = Gtk.Frame()
        glossary_frame.set_child(glossary_scroll)
        options_box.append(glossary_frame)

        # DeepL Formality dropdown (visible only when provider == "deepl")
        self.formality_row = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            visible=False,
        )
        formality_label = Gtk.Label(label=_("Formality"), xalign=0)
        formality_label.add_css_class("dim-label")
        self.formality_row.append(formality_label)
        self.formality_dropdown = _make_ellipsized_dropdown(
            [label for _code, label in _DEEPL_FORMALITY_OPTIONS],
            tooltip=_("DeepL formality preference"),
        )
        self.formality_dropdown.connect(
            "notify::selected", self._on_settings_widget_changed
        )
        self.formality_row.append(self.formality_dropdown)
        options_box.append(self.formality_row)

        self.skip_comments_check = Gtk.CheckButton(label=_("Skip Comment lines"))
        self.skip_comments_check.connect("toggled", self._on_settings_widget_changed)
        options_box.append(self.skip_comments_check)

        self.rtl_polish_check = Gtk.CheckButton(
            label=_("RTL punctuation & ASS encoding polish")
        )
        self.rtl_polish_check.connect("toggled", self._on_settings_widget_changed)
        options_box.append(self.rtl_polish_check)

        self.options_expander.set_child(options_box)
        content.append(self.options_expander)

        # Primary Actions row
        primary_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.translate_button = Gtk.Button(label=_("Translate"), hexpand=True)
        self.translate_button.add_css_class("suggested-action")
        self.translate_button.connect("clicked", self._on_translate_or_cancel_clicked)
        primary_actions.append(self.translate_button)

        self.retry_failed_button = Gtk.Button(label=_("Retry Failed"), visible=False)
        self.retry_failed_button.connect("clicked", self._on_retry_failed_clicked)
        primary_actions.append(self.retry_failed_button)
        content.append(primary_actions)

        # Reference & Export row
        if hasattr(Adw, "WrapBox"):
            ref_row = Adw.WrapBox(child_spacing=6, line_spacing=6)
        else:
            ref_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        self.load_reference_button = Gtk.Button(
            label=_("Load Reference…"),
            tooltip_text=_("Load an external subtitle file as original reference"),
            focus_on_click=False,
        )
        self.load_reference_button.connect("clicked", self._on_load_reference_clicked)
        ref_row.append(self.load_reference_button)

        self.export_button = Gtk.Button(
            label=_("Export Copy…"),
            tooltip_text=_("Export a translated copy of the current subtitles"),
            focus_on_click=False,
        )
        self.export_button.connect("clicked", self._on_export_clicked)
        ref_row.append(self.export_button)

        self.clear_reference_button = Gtk.Button(
            label=_("Clear Ref"),
            tooltip_text=_("Clear original reference text and translation statuses"),
            focus_on_click=False,
        )
        self.clear_reference_button.add_css_class("flat")
        self.clear_reference_button.connect("clicked", self._on_clear_reference_clicked)
        ref_row.append(self.clear_reference_button)
        content.append(ref_row)

        # Progress box
        self.progress_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=4,
            visible=False,
        )
        self.progress_bar = Gtk.ProgressBar()
        self.progress_box.append(self.progress_bar)
        self.progress_label = Gtk.Label(xalign=0, wrap=True)
        self.progress_label.add_css_class("dim-label")
        self.progress_label.add_css_class("caption")
        self.progress_box.append(self.progress_label)
        content.append(self.progress_box)

        # Cue Review section
        self.summary_label = Gtk.Label(xalign=0, wrap=True)
        self.summary_label.add_css_class("dim-label")
        content.append(self.summary_label)

        review_nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.filter_dropdown = _make_ellipsized_dropdown(
            [label for _status, label in _FILTERS],
            tooltip=_("Filter subtitles by translation status"),
        )
        self.filter_dropdown.connect("notify::selected", self._on_filter_changed)
        review_nav.append(self.filter_dropdown)

        self.previous_button = Gtk.Button(
            icon_name="go-up-symbolic",
            tooltip_text=_("Previous subtitle"),
            focus_on_click=False,
        )
        self.previous_button.connect("clicked", lambda _b: self._navigate(-1))
        review_nav.append(self.previous_button)

        self.next_button = Gtk.Button(
            icon_name="go-down-symbolic",
            tooltip_text=_("Next subtitle"),
            focus_on_click=False,
        )
        self.next_button.connect("clicked", lambda _b: self._navigate(1))
        review_nav.append(self.next_button)
        content.append(review_nav)

        # Compact selection toolbar for multi-line checkbox selection
        self.selection_bar = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=6,
            visible=False,
        )
        self.selection_count_label = Gtk.Label(
            label=_("Select lines to translate"),
            xalign=0,
            hexpand=True,
        )
        self.selection_count_label.add_css_class("dim-label")
        self.selection_count_label.add_css_class("caption")
        self.selection_count_label.add_css_class("numeric")
        self.selection_bar.append(self.selection_count_label)

        self.select_all_button = Gtk.Button(
            label=_("All"),
            tooltip_text=_("Select all visible subtitles"),
            valign=Gtk.Align.CENTER,
            focus_on_click=False,
        )
        self.select_all_button.add_css_class("flat")
        self.select_all_button.connect("clicked", self._on_select_all_clicked)
        self.selection_bar.append(self.select_all_button)

        self.select_none_button = Gtk.Button(
            label=_("None"),
            tooltip_text=_("Clear subtitle selection"),
            valign=Gtk.Align.CENTER,
            focus_on_click=False,
            sensitive=False,
        )
        self.select_none_button.add_css_class("flat")
        self.select_none_button.connect("clicked", self._on_select_none_clicked)
        self.selection_bar.append(self.select_none_button)
        content.append(self.selection_bar)

        self.cue_list_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.cue_list_box.add_css_class("boxed-list")
        self.cue_list_box.connect("row-activated", self._on_cue_row_activated)
        content.append(self.cue_list_box)

    # ------------------------------------------------------------------
    # Settings & Controls Sync
    # ------------------------------------------------------------------

    @staticmethod
    def _textview_text(textview: Gtk.TextView) -> str:
        buf = textview.get_buffer()
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)

    @staticmethod
    def _set_textview_text(textview: Gtk.TextView, text: str) -> None:
        buf = textview.get_buffer()
        current = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        if current != text:
            buf.set_text(text)

    @staticmethod
    def _ensure_language_in_dropdown(
        code: str,
        codes: list[str],
        dropdown: Gtk.DropDown,
        *,
        fallback: str,
    ) -> int:
        """Select or dynamically append ``code`` (matching case-insensitively)."""
        cleaned = (code or fallback).strip() or fallback
        lowered = cleaned.lower()
        for idx, existing in enumerate(codes):
            if existing.lower() == lowered:
                return idx
        codes.append(cleaned)
        model = dropdown.get_model()
        if isinstance(model, Gtk.StringList):
            model.append(get_language_name(cleaned))
        return len(codes) - 1

    def _apply_settings_to_widgets(self) -> None:
        self._cancel_settings_debounce()
        self._updating_settings = True
        try:
            if self.settings.provider in self._provider_ids:
                self.provider_dropdown.set_selected(
                    self._provider_ids.index(self.settings.provider)
                )

            src_idx = self._ensure_language_in_dropdown(
                self.settings.source_language,
                self._source_codes,
                self.source_lang_dropdown,
                fallback="auto",
            )
            self.source_lang_dropdown.set_selected(src_idx)

            tgt_idx = self._ensure_language_in_dropdown(
                self.settings.target_language,
                self._target_codes,
                self.target_lang_dropdown,
                fallback="en",
            )
            self.target_lang_dropdown.set_selected(tgt_idx)

            if self.settings.deepl_formality in self._formality_ids:
                self.formality_dropdown.set_selected(
                    self._formality_ids.index(self.settings.deepl_formality)
                )
            else:
                self.formality_dropdown.set_selected(0)

            self._set_textview_text(
                self.instructions_textview, self.settings.custom_instructions
            )
            self._set_textview_text(self.glossary_textview, self.settings.glossary)
            self.skip_comments_check.set_active(self.settings.skip_comments)
            self.rtl_polish_check.set_active(self.settings.apply_rtl_polish)
            self._update_provider_specific_ui()
        finally:
            self._updating_settings = False

    def _update_provider_specific_ui(self, *, refresh_api_key: bool = True) -> None:
        is_deepl = self.settings.provider == "deepl"
        self.formality_row.set_visible(is_deepl)
        self.swap_languages_button.set_sensitive(
            not self._running and self.settings.source_language.lower() != "auto"
        )
        if refresh_api_key:
            self._update_api_key_notice()

    def _update_api_key_notice(self) -> None:
        provider = get_provider(self.settings.provider)
        needs_key = provider.requires_api_key(self.settings)
        if needs_key:
            key, _source = self.secret_store.get_api_key(provider.id)
            missing = not bool(key)
        else:
            missing = False

        if missing:
            self.api_key_notice_label.set_text(
                _("API key required for %s.") % provider.display_name
            )
        self.api_key_notice.set_visible(missing)

    def _collect_settings_from_widgets(self) -> TranslationSettings:
        data = self.settings.to_dict()

        prov_idx = self.provider_dropdown.get_selected()
        if 0 <= prov_idx < len(self._provider_ids):
            data["provider"] = self._provider_ids[prov_idx]

        src_idx = self.source_lang_dropdown.get_selected()
        if 0 <= src_idx < len(self._source_codes):
            selected_src = self._source_codes[src_idx]
            if selected_src.lower() != self.settings.source_language.lower():
                data["source_language"] = selected_src

        tgt_idx = self.target_lang_dropdown.get_selected()
        if 0 <= tgt_idx < len(self._target_codes):
            selected_tgt = self._target_codes[tgt_idx]
            if selected_tgt.lower() != self.settings.target_language.lower():
                data["target_language"] = selected_tgt

        form_idx = self.formality_dropdown.get_selected()
        if 0 <= form_idx < len(self._formality_ids):
            data["deepl_formality"] = self._formality_ids[form_idx]

        data["custom_instructions"] = self._textview_text(self.instructions_textview)
        data["glossary"] = self._textview_text(self.glossary_textview)
        data["skip_comments"] = self.skip_comments_check.get_active()
        data["apply_rtl_polish"] = self.rtl_polish_check.get_active()
        return TranslationSettings.from_dict(data)

    def _cancel_settings_debounce(self) -> None:
        if self._settings_debounce_id:
            GLib.source_remove(self._settings_debounce_id)
            self._settings_debounce_id = 0

    def _on_text_settings_changed(self, *_args) -> None:
        if self._updating_settings or self._destroyed:
            return
        self._cancel_settings_debounce()
        self._settings_debounce_id = GLib.timeout_add(
            self.SETTINGS_DEBOUNCE_MS,
            self._on_settings_debounce_timeout,
        )

    def _on_settings_debounce_timeout(self) -> bool:
        self._settings_debounce_id = 0
        if self._destroyed:
            return GLib.SOURCE_REMOVE
        self._commit_settings(
            self._collect_settings_from_widgets(),
            refresh_provider_ui=False,
        )
        return GLib.SOURCE_REMOVE

    def flush_pending_settings(self) -> None:
        """Synchronously commit any debounced instructions or glossary edits."""
        if not self._settings_debounce_id:
            return
        self._cancel_settings_debounce()
        if self._destroyed:
            return
        self._commit_settings(
            self._collect_settings_from_widgets(),
            refresh_provider_ui=False,
        )

    def _commit_settings(
        self,
        updated: TranslationSettings,
        *,
        refresh_provider_ui: bool = True,
        refresh_api_key: bool = True,
    ) -> None:
        self._cancel_settings_debounce()
        self.settings = updated
        if refresh_provider_ui:
            self._update_provider_specific_ui(refresh_api_key=refresh_api_key)
        if callable(self.on_settings_changed):
            self.on_settings_changed(updated)

    def _on_provider_changed(self, *_args) -> None:
        if self._updating_settings:
            return
        self._commit_settings(
            self._collect_settings_from_widgets(),
            refresh_provider_ui=True,
            refresh_api_key=True,
        )

    def _on_language_changed(self, *_args) -> None:
        if self._updating_settings:
            return
        self._commit_settings(
            self._collect_settings_from_widgets(),
            refresh_provider_ui=True,
            refresh_api_key=False,
        )

    def _on_settings_widget_changed(self, *_args) -> None:
        if self._updating_settings:
            return
        self._commit_settings(
            self._collect_settings_from_widgets(),
            refresh_provider_ui=False,
        )

    def _on_swap_languages(self, _button=None) -> None:
        if self._running or self.settings.source_language.lower() == "auto":
            return
        self.flush_pending_settings()
        old_src = self.settings.source_language
        old_tgt = self.settings.target_language
        if not old_src or not old_tgt or old_tgt.lower() == "auto":
            return
        data = self.settings.to_dict()
        data["source_language"] = old_tgt
        data["target_language"] = old_src
        updated = TranslationSettings.from_dict(data)
        self.settings = updated
        self._apply_settings_to_widgets()
        if callable(self.on_settings_changed):
            self.on_settings_changed(updated)

    def _before_action(self) -> None:
        if callable(self.on_before_action):
            self.on_before_action()

    def _on_open_preferences_clicked(self, _button=None) -> None:
        self.flush_pending_settings()
        if callable(self.on_open_preferences):
            self.on_open_preferences()

    def _on_load_reference_clicked(self, _button=None) -> None:
        if self._running:
            return
        self._before_action()
        if callable(self.on_load_reference):
            self.on_load_reference()

    def _on_export_clicked(self, _button=None) -> None:
        if self._running:
            return
        self._before_action()
        if callable(self.on_export_translated):
            self.on_export_translated()

    def _on_clear_reference_clicked(self, _button=None) -> None:
        if self._running:
            return
        self._before_action()
        if callable(self.on_clear_reference):
            self.on_clear_reference()

    def _on_toggle_reference_toggled(self, button: Gtk.ToggleButton) -> None:
        if self._syncing_reference_toggle:
            return
        if callable(self.on_toggle_reference):
            self.on_toggle_reference(button.get_active())

    def set_reference_toggle_state(
        self, active: bool, *, sensitive: Optional[bool] = None
    ) -> None:
        """Sync standalone ``toggle_reference_button`` without emitting ``toggled``."""
        if self.toggle_reference_button.get_action_name():
            return
        self._syncing_reference_toggle = True
        try:
            if self.toggle_reference_button.get_active() != bool(active):
                self.toggle_reference_button.set_active(bool(active))
            if sensitive is not None:
                self.toggle_reference_button.set_sensitive(bool(sensitive))
        finally:
            self._syncing_reference_toggle = False

    def _on_scope_changed(self, *_args) -> None:
        self._sync_translate_button()

    def _on_translate_or_cancel_clicked(self, _button=None) -> None:
        if self._running:
            self.cancel_translation()
        else:
            self.start_translation()

    def _on_retry_failed_clicked(self, _button=None) -> None:
        if self._running or self.document is None:
            return
        failed_indices = compute_target_indices(
            self.document,
            self.session,
            "failed",
            self._selected_indices,
        )
        if failed_indices:
            self.start_translation(indices=failed_indices)

    # ------------------------------------------------------------------
    # Public Window Integration API
    # ------------------------------------------------------------------

    def set_settings(self, settings: Optional[TranslationSettings]) -> None:
        """Sync updated ``TranslationSettings`` without firing change callbacks."""
        self.settings = (
            TranslationSettings.from_dict(settings.to_dict())
            if isinstance(settings, TranslationSettings)
            else TranslationSettings.from_dict(settings)
        )
        if self._destroyed:
            self._cancel_settings_debounce()
            return
        self._apply_settings_to_widgets()

    def _on_destroy(self, *_args) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        parent = self.parent_window
        if parent is not None and self._parent_signal_ids:
            for handler_id in self._parent_signal_ids:
                if GObject.signal_handler_is_connected(parent, handler_id):
                    parent.disconnect(handler_id)
            self._parent_signal_ids.clear()
        self.cancel_and_invalidate()

    def cancel_and_invalidate(self) -> None:
        """Cancel active work, invalidate late worker callbacks, and detach state."""
        if not self._destroyed:
            self.flush_pending_settings()
        else:
            self._cancel_settings_debounce()

        was_running = self._running
        if self._cancel_event is not None:
            self._cancel_event.set()
        self._active_run_id += 1
        self._running = False
        self._cancelling = False
        self._cancel_event = None
        self._worker_thread = None

        self.document = None
        self.session = TranslationSession()
        self._selected_indices = []
        self._selected_indices_set = set()
        self._last_checked_index = None
        self._shift_click_index = None
        self._current_index = None

        if self._destroyed:
            return

        self._rendered_limit = self.RENDER_LIMIT
        self.progress_box.set_visible(False)
        self.progress_bar.set_fraction(0.0)
        self.progress_label.set_text("")

        if was_running and callable(self.on_busy_changed):
            self.on_busy_changed(False)

        self._sync_running_ui()
        self.refresh()

    def set_document(
        self,
        document: Optional[SubtitleDocument],
        session: Optional[TranslationSession],
    ) -> None:
        """Switch the active document and translation session cleanly."""
        if not self._destroyed:
            self.flush_pending_settings()
        else:
            self._cancel_settings_debounce()

        was_running = self._running
        if self._cancel_event is not None:
            self._cancel_event.set()
        self._active_run_id += 1
        self._running = False
        self._cancelling = False
        self._cancel_event = None
        self._worker_thread = None

        self.document = document
        self.session = session if session is not None else TranslationSession()
        self._selected_indices = []
        self._selected_indices_set = set()
        self._last_checked_index = None
        self._shift_click_index = None
        self._current_index = None

        if self._destroyed:
            return

        self._rendered_limit = self.RENDER_LIMIT
        self.progress_box.set_visible(False)
        self.progress_bar.set_fraction(0.0)
        self.progress_label.set_text("")

        if was_running and callable(self.on_busy_changed):
            self.on_busy_changed(False)

        self._sync_running_ui()
        self.refresh()

    def get_selected_indices(self) -> list[int]:
        """Return the sorted 0-based indices of currently selected subtitles."""
        return list(self._selected_indices)

    def set_selected_indices(
        self,
        indices: Iterable[int],
        *,
        auto_select_scope: bool = False,
    ) -> None:
        """Update the editor's current selection without firing change callbacks."""
        count = len(self.document.entries) if self.document is not None else 0
        cleaned = sorted(
            {idx for idx in (indices or ()) if isinstance(idx, int) and 0 <= idx < count}
        )
        selection_changed = cleaned != self._selected_indices
        self._selected_indices = cleaned
        self._selected_indices_set = set(cleaned)
        self._shift_click_index = None
        if not cleaned:
            self._last_checked_index = None
        elif selection_changed and self._last_checked_index not in self._selected_indices_set:
            self._last_checked_index = cleaned[-1]

        if cleaned:
            self._current_index = cleaned[0]
        else:
            self._current_index = None
        self._sync_current_highlight()

        self._sync_row_checkboxes()
        if auto_select_scope and len(cleaned) > 1 and not self._running:
            self._set_scope_to_selected()
        self._sync_selection_bar()
        self._sync_translate_button()

    def present(self, _parent=None) -> None:
        """Show the panel and refresh its state."""
        self.set_visible(True)
        self.refresh()

    def close(self) -> None:
        """Cancel any active translation, hide the panel, and emit ``closed``."""
        self.flush_pending_settings()
        if self._running:
            self.cancel_translation()
        self.set_visible(False)
        if callable(self.on_close):
            self.on_close()
        self.emit("closed")

    # ------------------------------------------------------------------
    # Translation Execution & Threading
    # ------------------------------------------------------------------

    def start_translation(self, indices: Optional[list[int]] = None) -> bool:
        """Start an asynchronous translation run for ``indices`` or the active scope."""
        return self._begin_translation(indices=indices, single_cue_index=None)

    def translate_single_cue(self, index: int) -> bool:
        """Translate one cue via the same async worker and single-undo apply path."""
        if self.document is None or not (0 <= index < len(self.document.entries)):
            return False
        return self._begin_translation(indices=[index], single_cue_index=index)

    def cancel_translation(self) -> None:
        """Request cooperative cancellation of the active background translation run."""
        if not self._running or self._cancel_event is None or self._cancelling:
            return
        self._cancelling = True
        self._cancel_event.set()
        self.progress_label.set_text(_("Cancelling…"))
        self.translate_button.set_sensitive(False)

    def _begin_translation(
        self,
        *,
        indices: Optional[list[int]],
        single_cue_index: Optional[int],
    ) -> bool:
        if self._destroyed or self._running or self.document is None or not self.document.entries:
            return False

        self.flush_pending_settings()
        self._before_action()

        if indices is None:
            target_indices = compute_target_indices(
                self.document,
                self.session,
                self.selected_scope,
                self._selected_indices,
            )
        else:
            count = len(self.document.entries)
            target_indices = sorted(
                {idx for idx in indices if isinstance(idx, int) and 0 <= idx < count}
            )

        if not target_indices:
            self.progress_bar.set_fraction(0.0)
            self.progress_label.set_text(_("No subtitles match the selected scope."))
            self.progress_box.set_visible(True)
            return False

        session_activated = False
        if not self.session.is_active:
            self.session.snapshot_document(self.document, preserve_existing=True)
            session_activated = True
        elif self.session.reference_path is None:
            self.session.snapshot_document(self.document, preserve_existing=True)

        self._active_run_id += 1
        run_id = self._active_run_id
        run_document = self.document
        run_session = self.session
        run_settings = TranslationSettings.from_dict(self.settings.to_dict())
        run_entries = {idx: run_document.entries[idx] for idx in target_indices}
        snapshot_entries = [
            SubtitleEntry(
                index=e.index,
                start_time=e.start_time,
                end_time=e.end_time,
                text=e.text,
                style=e.style,
                layer=e.layer,
                actor=e.actor,
                effect=e.effect,
                is_comment=e.is_comment,
            )
            for e in run_document.entries
        ]
        snapshot_document = SubtitleDocument(
            format=run_document.format,
            entries=snapshot_entries,
            styles=[copy.deepcopy(s) for s in (run_document.styles or [])],
            metadata=dict(run_document.metadata or {}),
            file_path=run_document.file_path,
            encoding=run_document.encoding,
        )
        cancel_event = threading.Event()

        self._cancel_event = cancel_event
        self._running = True
        self._cancelling = False

        self.progress_bar.set_fraction(0.0)
        if single_cue_index is not None:
            self.progress_label.set_text(
                _("Translating subtitle #%d…") % (single_cue_index + 1)
            )
        else:
            self.progress_label.set_text(_("Translating…"))
        self.progress_box.set_visible(True)
        self._sync_running_ui()

        if session_activated and callable(self.on_session_changed):
            self.on_session_changed()
        if callable(self.on_busy_changed):
            self.on_busy_changed(True)

        worker = threading.Thread(
            target=self._worker_main,
            args=(
                run_id,
                run_document,
                snapshot_document,
                run_session,
                run_entries,
                target_indices,
                run_settings,
                single_cue_index,
                cancel_event,
            ),
            daemon=True,
            name=f"gsub-translate-{run_id}",
        )
        self._worker_thread = worker
        worker.start()
        return True

    @staticmethod
    def _compute_fallback_rtl_styles(
        document: SubtitleDocument,
        settings: TranslationSettings,
        translations: dict[int, str],
    ) -> list[str]:
        if (
            not translations
            or document.format not in _ASS_FORMATS
            or not settings.apply_rtl_polish
            or not is_rtl_language(settings.target_language)
        ):
            return []
        seen: set[str] = set()
        styles: list[str] = []
        entry_count = len(document.entries)
        for idx in sorted(translations):
            if 0 <= idx < entry_count:
                entry = document.entries[idx]
                for style_name in find_styles_needing_rtl_encoding(
                    translations[idx], entry.style, document.styles
                ):
                    if style_name not in seen:
                        seen.add(style_name)
                        styles.append(style_name)
        return styles

    def _worker_main(
        self,
        run_id: int,
        run_document: SubtitleDocument,
        snapshot_document: SubtitleDocument,
        run_session: TranslationSession,
        run_entries: dict[int, object],
        target_indices: list[int],
        run_settings: TranslationSettings,
        single_cue_index: Optional[int],
        cancel_event: threading.Event,
    ) -> None:
        accumulated_translations: dict[int, str] = {}
        accumulated_errors: dict[int, str] = {}
        fatal_error: Optional[str] = None
        result: Optional[TranslationRunResult] = None

        def on_batch_done(
            batch_translations: dict[int, str],
            batch_errors: dict[int, str],
        ) -> None:
            if batch_translations:
                accumulated_translations.update(batch_translations)
            if batch_errors:
                accumulated_errors.update(batch_errors)

        def on_progress(progress: TranslationProgress) -> None:
            GLib.idle_add(self._on_worker_progress, run_id, progress)

        try:
            result = self.service.translate_document(
                snapshot_document,
                run_settings,
                indices=target_indices,
                secret_store=self.secret_store,
                cancel_event=cancel_event,
                on_batch_done=on_batch_done,
                on_progress=on_progress,
            )
        except TranslationCancelledError:
            result = TranslationRunResult(
                translations=dict(accumulated_translations),
                errors=dict(accumulated_errors),
                cancelled=True,
                rtl_style_names=self._compute_fallback_rtl_styles(
                    snapshot_document, run_settings, accumulated_translations
                ),
            )
        except (AuthError, TranslationError) as exc:
            fatal_error = str(exc)
            result = TranslationRunResult(
                translations=dict(accumulated_translations),
                errors=dict(accumulated_errors),
                cancelled=cancel_event.is_set(),
                rtl_style_names=self._compute_fallback_rtl_styles(
                    snapshot_document, run_settings, accumulated_translations
                ),
            )
        except Exception as exc:  # pragma: no cover - defensive guard
            fatal_error = str(exc)
            result = TranslationRunResult(
                translations=dict(accumulated_translations),
                errors=dict(accumulated_errors),
                cancelled=cancel_event.is_set(),
                rtl_style_names=self._compute_fallback_rtl_styles(
                    snapshot_document, run_settings, accumulated_translations
                ),
            )
        else:
            # Ensure any batch updates emitted via on_batch_done are merged cleanly.
            if accumulated_translations:
                merged_t = dict(accumulated_translations)
                merged_t.update(result.translations)
                result.translations = merged_t
            if accumulated_errors:
                merged_e = dict(accumulated_errors)
                merged_e.update(result.errors)
                result.errors = merged_e
            if cancel_event.is_set():
                result.cancelled = True

        GLib.idle_add(
            self._on_worker_finished,
            run_id,
            run_document,
            run_session,
            run_entries,
            run_settings,
            single_cue_index,
            result,
            fatal_error,
        )

    def _on_worker_progress(
        self,
        run_id: int,
        progress: TranslationProgress,
    ) -> bool:
        if (
            self._destroyed
            or self.document is None
            or run_id != self._active_run_id
            or not self._running
        ):
            return GLib.SOURCE_REMOVE

        done = progress.completed + progress.failed
        if progress.total > 0:
            fraction = max(0.0, min(1.0, done / progress.total))
            self.progress_bar.set_fraction(fraction)
        else:
            self.progress_bar.set_fraction(0.0)

        if not self._cancelling:
            if progress.message and progress.total > 0:
                self.progress_label.set_text(
                    f"{progress.message} ({done}/{progress.total})"
                )
            elif progress.message:
                self.progress_label.set_text(progress.message)
        return GLib.SOURCE_REMOVE

    def _on_worker_finished(
        self,
        run_id: int,
        run_document: SubtitleDocument,
        run_session: TranslationSession,
        run_entries: dict[int, object],
        run_settings: TranslationSettings,
        single_cue_index: Optional[int],
        result: TranslationRunResult,
        fatal_error: Optional[str],
    ) -> bool:
        if self._destroyed or run_id != self._active_run_id:
            return GLib.SOURCE_REMOVE

        self._running = False
        self._cancelling = False
        self._cancel_event = None
        self._worker_thread = None

        if (
            self.document is None
            or run_document is not self.document
            or run_session is not self.session
        ):
            self._sync_running_ui()
            if callable(self.on_busy_changed):
                self.on_busy_changed(False)
            return GLib.SOURCE_REMOVE

        # Flush any pending debounced editor edits BEFORE marking statuses so a
        # late mid-run edit flush never overwrites CueStatus.TRANSLATED with EDITED.
        self._before_action()
        if (
            self._destroyed
            or run_id != self._active_run_id
            or self.document is None
            or run_document is not self.document
            or run_session is not self.session
        ):
            if not self._destroyed:
                self._sync_running_ui()
                if callable(self.on_busy_changed):
                    self.on_busy_changed(False)
            return GLib.SOURCE_REMOVE

        # 1. Remap results onto live entry indices by object identity (skipping
        #    any cues deleted mid-run) and update session statuses before apply.
        live_index_by_id = {
            id(live_entry): live_idx
            for live_idx, live_entry in enumerate(run_document.entries)
        }

        remapped_translations: dict[int, str] = {}
        for idx, translated_text in result.translations.items():
            entry = run_entries.get(idx)
            if entry is None:
                continue
            live_idx = live_index_by_id.get(id(entry))
            if live_idx is None:
                continue
            remapped_translations[live_idx] = translated_text
            run_session.mark_translated(entry)

        remapped_errors: dict[int, str] = {}
        for idx, err_msg in result.errors.items():
            entry = run_entries.get(idx)
            if entry is None:
                continue
            live_idx = live_index_by_id.get(id(entry))
            if live_idx is None:
                continue
            remapped_errors[live_idx] = err_msg
            run_session.mark_failed(entry, err_msg)

        remapped_skipped: dict[int, str] = {}
        for idx, reason in result.skipped.items():
            entry = run_entries.get(idx)
            if entry is None:
                continue
            live_idx = live_index_by_id.get(id(entry))
            if live_idx is None:
                continue
            remapped_skipped[live_idx] = reason
            run_session.mark_skipped(entry, reason)

        result.translations = remapped_translations
        result.errors = remapped_errors
        result.skipped = remapped_skipped

        # 2. Apply ALL completed translations in ONE undoable batch call.
        if remapped_translations and callable(self.on_apply_translations):
            description = self._format_apply_description(
                len(remapped_translations),
                run_settings.target_language,
                single_cue_index=single_cue_index,
            )
            self._applying = True
            try:
                self.on_apply_translations(
                    dict(remapped_translations),
                    list(result.rtl_style_names),
                    description,
                )
            finally:
                self._applying = False

        # 3. Update progress bar & summary text.
        self._update_finish_progress(result, fatal_error)

        # 4. Notify listeners and refresh panel UI.
        self._sync_running_ui()
        if callable(self.on_busy_changed):
            self.on_busy_changed(False)
        if callable(self.on_run_finished):
            self.on_run_finished(result)
        if callable(self.on_session_changed):
            self.on_session_changed()
        self.refresh()
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _format_apply_description(
        translated_count: int,
        target_language: str,
        *,
        single_cue_index: Optional[int],
    ) -> str:
        if single_cue_index is not None and translated_count == 1:
            return _("Translate subtitle #%d") % (single_cue_index + 1)
        lang_name = get_language_name(target_language)
        if translated_count == 1:
            return _("Translate 1 subtitle to %s") % lang_name
        return _("Translate %(count)d subtitles to %(language)s") % {
            "count": translated_count,
            "language": lang_name,
        }

    def _update_finish_progress(
        self,
        result: TranslationRunResult,
        fatal_error: Optional[str],
    ) -> None:
        translated = len(result.translations)
        failed = len(result.errors)
        skipped = len(result.skipped)

        if fatal_error:
            if translated:
                self.progress_label.set_text(
                    _("Stopped after %(count)d translated: %(error)s")
                    % {"count": translated, "error": fatal_error}
                )
            else:
                self.progress_label.set_text(fatal_error)
            self.progress_bar.set_fraction(0.0)
        elif result.cancelled:
            if translated:
                self.progress_label.set_text(
                    _("Cancelled — kept %d translated subtitle(s)") % translated
                )
            else:
                self.progress_label.set_text(_("Translation cancelled"))
        else:
            parts: list[str] = []
            if translated:
                parts.append(_("%d translated") % translated)
            if failed:
                parts.append(_("%d failed") % failed)
            if skipped:
                parts.append(_("%d skipped") % skipped)
            self.progress_label.set_text(
                " · ".join(parts) if parts else _("Nothing to translate")
            )
            self.progress_bar.set_fraction(1.0 if (translated or failed or skipped) else 0.0)

        self.progress_box.set_visible(True)

    def _sync_running_ui(self) -> None:
        running = self._running
        if running:
            self.translate_button.set_label(_("Cancel"))
            self.translate_button.set_tooltip_text(None)
            self.translate_button.remove_css_class("suggested-action")
            self.translate_button.add_css_class("destructive-action")
            self.translate_button.set_sensitive(not self._cancelling)
        else:
            self.translate_button.remove_css_class("destructive-action")
            self.translate_button.add_css_class("suggested-action")

        for widget in (
            self.provider_dropdown,
            self.source_lang_dropdown,
            self.target_lang_dropdown,
            self.scope_dropdown,
            self.instructions_textview,
            self.glossary_textview,
            self.formality_dropdown,
            self.skip_comments_check,
            self.rtl_polish_check,
        ):
            widget.set_sensitive(not running)

        self.swap_languages_button.set_sensitive(
            not running and self.settings.source_language.lower() != "auto"
        )
        self._sync_action_sensitivity()
        self._sync_selection_bar()
        for row in self._rows:
            row.check_button.set_sensitive(not running)
            row.translate_button.set_sensitive(not running)
            row.revert_button.set_sensitive(
                not running and row.can_revert and callable(self.on_revert_cue)
            )

    def _sync_translate_button(self) -> None:
        if self._running:
            return
        has_entries = bool(self.document is not None and self.document.entries)
        if self.selected_scope == "selected":
            count = len(self._selected_indices)
            if count == 0:
                self.translate_button.set_label(_("Translate Selected"))
                self.translate_button.set_sensitive(False)
                self.translate_button.set_tooltip_text(
                    _("Select one or more subtitles below to translate")
                )
            elif count == 1:
                self.translate_button.set_label(_("Translate 1 Selected"))
                self.translate_button.set_sensitive(has_entries)
                self.translate_button.set_tooltip_text(None)
            else:
                self.translate_button.set_label(_("Translate %d Selected") % count)
                self.translate_button.set_sensitive(has_entries)
                self.translate_button.set_tooltip_text(None)
        else:
            self.translate_button.set_label(_("Translate"))
            self.translate_button.set_sensitive(has_entries)
            self.translate_button.set_tooltip_text(None)

    def _session_has_meaningful_reference(self) -> bool:
        """Return True when the active session holds real reference/status data."""
        if self.document is None or self.session is None or not self.session.is_active:
            return False
        if self.session.reference_path is not None:
            return any(
                self.session.get_original_text(entry, idx) is not None
                for idx, entry in enumerate(self.document.entries)
            )
        return any(
            self.session.get_status(entry) != CueStatus.UNTRANSLATED
            for entry in self.document.entries
        )

    def _sync_action_sensitivity(self) -> None:
        has_doc = self.document is not None
        has_entries = bool(has_doc and self.document.entries)
        running = self._running

        if not running:
            self._sync_translate_button()

        failed_count = 0
        if has_doc and self.session is not None:
            failed_count = self.session.counts(self.document)[CueStatus.FAILED]
        can_retry = failed_count > 0 and not running
        self.retry_failed_button.set_visible(can_retry)
        self.retry_failed_button.set_sensitive(can_retry)

        self.load_reference_button.set_sensitive(has_doc and not running)
        self.export_button.set_sensitive(has_entries and not running)
        self.clear_reference_button.set_sensitive(
            self._session_has_meaningful_reference() and not running
        )

    # ------------------------------------------------------------------
    # Multi-line Selection Helpers
    # ------------------------------------------------------------------

    def _set_scope_to_selected(self) -> None:
        if self.selected_scope != "selected" and "selected" in self._scope_ids:
            self.scope_dropdown.set_selected(self._scope_ids.index("selected"))

    def _prune_selected_indices(self) -> None:
        count = len(self.document.entries) if self.document is not None else 0
        if not self._selected_indices:
            if count == 0:
                self._last_checked_index = None
            return
        pruned = [idx for idx in self._selected_indices if 0 <= idx < count]
        if len(pruned) != len(self._selected_indices):
            self._selected_indices = pruned
            self._selected_indices_set = set(pruned)
            if self._last_checked_index is not None and not (
                0 <= self._last_checked_index < count
            ):
                self._last_checked_index = None

    def _sync_row_checkboxes(self) -> None:
        self._syncing_checkboxes = True
        try:
            for row in self._rows:
                active = row.cue_index in self._selected_indices_set
                if row.check_button.get_active() != active:
                    row.check_button.set_active(active)
        finally:
            self._syncing_checkboxes = False

    def _sync_selection_bar(self) -> None:
        has_entries = bool(self.document is not None and self.document.entries)
        self.selection_bar.set_visible(has_entries)

        count = len(self._selected_indices)
        if count > 0:
            self.selection_count_label.set_text(_("%d selected") % count)
        else:
            self.selection_count_label.set_text(_("Select lines to translate"))

        running = self._running
        self.select_all_button.set_sensitive(
            not running and bool(self._filtered_indices)
        )
        self.select_none_button.set_sensitive(not running and count > 0)

    def _apply_user_selection_change(
        self,
        new_selected_set: set[int],
        *,
        auto_switch_scope: bool = True,
    ) -> None:
        count = len(self.document.entries) if self.document is not None else 0
        cleaned = sorted(
            idx for idx in new_selected_set if isinstance(idx, int) and 0 <= idx < count
        )
        changed = cleaned != self._selected_indices
        self._selected_indices = cleaned
        self._selected_indices_set = set(cleaned)
        self._sync_row_checkboxes()

        if auto_switch_scope and cleaned and self.selected_scope != "selected":
            self._set_scope_to_selected()

        self._sync_selection_bar()
        self._sync_translate_button()

        if changed and callable(self.on_selection_changed):
            self.on_selection_changed(list(self._selected_indices))

    def _on_select_all_clicked(self, _button=None) -> None:
        if self._running or not self._filtered_indices:
            return
        self._last_checked_index = None
        self._shift_click_index = None
        self._apply_user_selection_change(set(self._filtered_indices))

    def _on_select_none_clicked(self, _button=None) -> None:
        if self._running or not self._selected_indices:
            return
        self._last_checked_index = None
        self._shift_click_index = None
        self._apply_user_selection_change(set(), auto_switch_scope=False)

    def _on_row_check_pressed(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        _x: float,
        _y: float,
        cue_index: int,
    ) -> None:
        if self._running:
            self._shift_click_index = None
            return
        shift_held = bool(
            gesture.get_current_event_state() & Gdk.ModifierType.SHIFT_MASK
        )
        self._shift_click_index = cue_index if shift_held else None

    def _on_row_check_released(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
        cue_index: int,
    ) -> None:
        if self._running:
            self._shift_click_index = None
            return
        check_button = gesture.get_widget()
        if (
            check_button is not None
            and check_button.get_width() > 0
            and check_button.get_height() > 0
            and not check_button.contains(x, y)
        ):
            self._shift_click_index = None
            return
        if gesture.get_current_event_state() & Gdk.ModifierType.SHIFT_MASK:
            self._shift_click_index = cue_index

    def _on_row_check_toggled(
        self,
        check_button: Gtk.CheckButton,
        cue_index: int,
    ) -> None:
        if self._syncing_checkboxes:
            return
        if self._running:
            self._shift_click_index = None
            self._sync_row_checkboxes()
            return

        new_active = check_button.get_active()
        use_range = self._shift_click_index == cue_index
        self._shift_click_index = None
        self._apply_row_toggle(cue_index, new_active, extend_range=use_range)

    def _apply_row_toggle(
        self,
        cue_index: int,
        active: bool,
        *,
        extend_range: bool = False,
    ) -> None:
        updated = set(self._selected_indices_set)
        target_indices: list[int] = [cue_index]

        if (
            extend_range
            and self._last_checked_index is not None
            and self._last_checked_index in self._filtered_indices
            and cue_index in self._filtered_indices
        ):
            anchor_pos = self._filtered_indices.index(self._last_checked_index)
            target_pos = self._filtered_indices.index(cue_index)
            lo = min(anchor_pos, target_pos)
            hi = max(anchor_pos, target_pos)
            target_indices = self._filtered_indices[lo : hi + 1]

        if active:
            updated.update(target_indices)
        else:
            updated.difference_update(target_indices)

        self._last_checked_index = cue_index
        self._apply_user_selection_change(updated)

    # ------------------------------------------------------------------
    # Review List Rendering, Filtering & Navigation
    # ------------------------------------------------------------------

    def _on_filter_changed(self, *_args) -> None:
        selected = self.filter_dropdown.get_selected()
        self._filter_status = (
            _FILTERS[selected][0] if 0 <= selected < len(_FILTERS) else None
        )
        self._rendered_limit = self.RENDER_LIMIT
        self._render_cue_list()

    def refresh(self) -> None:
        """Rebuild summary counts, API key notice, action states, and cue review list."""
        if self._applying or self._destroyed:
            return
        self._prune_selected_indices()
        self._update_api_key_notice()
        self._update_summary_label()
        self._render_cue_list()
        self._sync_action_sensitivity()

    def _update_summary_label(self) -> None:
        if self.document is None or not self.document.entries:
            self.summary_label.set_text(_("No subtitles"))
            return

        counts = self.session.counts(self.document)
        parts: list[str] = []
        if counts[CueStatus.TRANSLATED]:
            parts.append(_("%d translated") % counts[CueStatus.TRANSLATED])
        if counts[CueStatus.EDITED]:
            parts.append(_("%d edited") % counts[CueStatus.EDITED])
        if counts[CueStatus.FAILED]:
            parts.append(_("%d failed") % counts[CueStatus.FAILED])
        if counts[CueStatus.SKIPPED]:
            parts.append(_("%d skipped") % counts[CueStatus.SKIPPED])
        if counts[CueStatus.UNTRANSLATED]:
            parts.append(_("%d untranslated") % counts[CueStatus.UNTRANSLATED])

        self.summary_label.set_text(" · ".join(parts) if parts else _("No subtitles"))

    def _compute_filtered_indices(self) -> list[int]:
        if self.document is None or not self.document.entries:
            return []
        if self._filter_status is None:
            return list(range(len(self.document.entries)))
        target_status = self._filter_status
        return [
            idx
            for idx, entry in enumerate(self.document.entries)
            if self.session.get_status(entry) == target_status
        ]

    def _make_cue_row(self, index: int) -> Gtk.ListBoxRow:
        entry = self.document.entries[index]
        fmt = self.document.format
        status = self.session.get_status(entry)
        error_msg = self.session.get_error(entry)
        orig_raw = self.session.get_original_text(entry, index)

        row = Gtk.ListBoxRow(activatable=True)
        row.cue_index = index

        row_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            margin_top=8,
            margin_bottom=8,
            margin_start=8,
            margin_end=8,
        )

        check_button = Gtk.CheckButton(
            valign=Gtk.Align.CENTER,
            focus_on_click=False,
            tooltip_text=_("Select subtitle for translation (Shift+click for range)"),
        )
        check_button.set_active(index in self._selected_indices_set)
        check_button.set_sensitive(not self._running)

        click_gesture = Gtk.GestureClick.new()
        click_gesture.set_button(1)
        click_gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        click_gesture.connect("pressed", self._on_row_check_pressed, index)
        click_gesture.connect("released", self._on_row_check_released, index)
        check_button.add_controller(click_gesture)
        check_button.connect("toggled", self._on_row_check_toggled, index)
        row_box.append(check_button)

        outer = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=4,
            hexpand=True,
        )

        # Header line: #index + status pill + spacer + Translate & Revert buttons
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        num_label = Gtk.Label(label=f"#{index + 1}", xalign=0)
        num_label.add_css_class("caption")
        num_label.add_css_class("dim-label")
        num_label.add_css_class("numeric")
        top.append(num_label)

        pill_text, pill_css = _STATUS_PILL_META[status]
        status_pill = Gtk.Label(label=pill_text, valign=Gtk.Align.CENTER)
        status_pill.add_css_class("translation-pill")
        status_pill.add_css_class("caption")
        if pill_css:
            status_pill.add_css_class(pill_css)
        if error_msg:
            status_pill.set_tooltip_text(error_msg)
        top.append(status_pill)

        spacer = Gtk.Box(hexpand=True)
        top.append(spacer)

        translate_btn = Gtk.Button(
            icon_name="gsub-translate-symbolic",
            tooltip_text=_("Translate this subtitle"),
            focus_on_click=False,
        )
        translate_btn.add_css_class("flat")
        translate_btn.set_sensitive(not self._running)
        translate_btn.connect(
            "clicked", lambda _b, cue_idx=index: self.translate_single_cue(cue_idx)
        )
        top.append(translate_btn)

        can_revert = (orig_raw is not None and entry.text != orig_raw) or status in (
            CueStatus.TRANSLATED,
            CueStatus.EDITED,
        )
        revert_btn = Gtk.Button(
            icon_name="edit-undo-symbolic",
            tooltip_text=_("Revert to original text"),
            focus_on_click=False,
            visible=can_revert,
        )
        revert_btn.add_css_class("flat")
        revert_btn.set_sensitive(
            can_revert and not self._running and callable(self.on_revert_cue)
        )
        revert_btn.connect(
            "clicked", lambda _b, cue_idx=index: self._on_revert_cue_clicked(cue_idx)
        )
        top.append(revert_btn)
        outer.append(top)

        # Clean original snippet
        source_raw = orig_raw if orig_raw is not None else entry.text
        orig_snippet = _format_cue_snippet(source_raw, fmt)
        show_current = (
            status in (CueStatus.TRANSLATED, CueStatus.EDITED)
            and orig_raw is not None
        ) or (orig_raw is not None and orig_raw != entry.text)

        orig_label = Gtk.Label(
            label=orig_snippet if orig_snippet else _("(Empty)"),
            xalign=0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        orig_label.set_use_markup(False)
        if show_current or not orig_snippet:
            orig_label.add_css_class("caption")
            orig_label.add_css_class("dim-label")
        if orig_snippet:
            _apply_bidi_direction(orig_label, source_raw, fmt)
        outer.append(orig_label)

        # Current translated/edited snippet
        current_label: Optional[Gtk.Label] = None
        if show_current:
            cur_snippet = _format_cue_snippet(entry.text, fmt)
            current_label = Gtk.Label(
                label=cur_snippet if cur_snippet else _("(Empty)"),
                xalign=0,
                ellipsize=Pango.EllipsizeMode.END,
            )
            current_label.set_use_markup(False)
            if not cur_snippet:
                current_label.add_css_class("dim-label")
            else:
                _apply_bidi_direction(current_label, entry.text, fmt)
            outer.append(current_label)

        # Error or skip reason caption
        error_label: Optional[Gtk.Label] = None
        if status == CueStatus.FAILED and error_msg:
            error_label = Gtk.Label(label=error_msg, xalign=0, wrap=True)
            error_label.set_use_markup(False)
            error_label.add_css_class("caption")
            error_label.add_css_class("error")
            error_label.set_tooltip_text(error_msg)
            outer.append(error_label)
        elif status == CueStatus.SKIPPED and error_msg:
            error_label = Gtk.Label(label=error_msg, xalign=0, wrap=True)
            error_label.set_use_markup(False)
            error_label.add_css_class("caption")
            error_label.add_css_class("dim-label")
            outer.append(error_label)

        row_box.append(outer)
        row.set_child(row_box)
        row.check_button = check_button
        row.check_click_gesture = click_gesture
        row.status_pill = status_pill
        row.original_label = orig_label
        row.current_label = current_label
        row.error_label = error_label
        row.translate_button = translate_btn
        row.revert_button = revert_btn
        row.can_revert = can_revert
        return row

    def _sync_show_more_row(self, remaining: int) -> None:
        if remaining > 0:
            title = _("Show more (%d remaining)") % remaining
            if self._show_more_row is None:
                row = Adw.ActionRow(title=title, activatable=True)
                row.set_use_markup(False)
                row.connect("activated", self._on_show_more_activated)
                self.cue_list_box.append(row)
                self._show_more_row = row
            elif self._show_more_row.get_title() != title:
                self._show_more_row.set_title(title)
        elif self._show_more_row is not None:
            self.cue_list_box.remove(self._show_more_row)
            self._show_more_row = None

    def _ensure_rendered_through(self, filtered_pos: int) -> None:
        """Append cue rows until ``filtered_pos`` is rendered in ``cue_list_box``."""
        needed = filtered_pos + 1
        if needed <= len(self._rows):
            return
        total = len(self._filtered_indices)
        if needed > self._rendered_limit:
            chunks = (needed + self.RENDER_LIMIT - 1) // self.RENDER_LIMIT
            self._rendered_limit = chunks * self.RENDER_LIMIT
        visible_count = min(total, self._rendered_limit)
        old_count = len(self._rows)
        remaining = total - visible_count

        if self._show_more_row is not None:
            self.cue_list_box.remove(self._show_more_row)
            self._show_more_row = None

        for idx in self._filtered_indices[old_count:visible_count]:
            row = self._make_cue_row(idx)
            self.cue_list_box.append(row)
            self._rows.append(row)
            self._rows_by_index[idx] = row

        self._sync_show_more_row(remaining)

    def _on_show_more_activated(self, _row) -> None:
        self._ensure_rendered_through(len(self._rows) + self.RENDER_LIMIT - 1)
        self._sync_current_highlight()

    def _render_cue_list(self) -> None:
        self._filtered_indices = self._compute_filtered_indices()
        total = len(self._filtered_indices)
        visible_count = min(total, self._rendered_limit)
        remaining = total - visible_count

        self._rows.clear()
        self._rows_by_index.clear()
        self._show_more_row = None
        self._last_accent_row = None
        while child := self.cue_list_box.get_first_child():
            self.cue_list_box.remove(child)

        for idx in self._filtered_indices[:visible_count]:
            row = self._make_cue_row(idx)
            self.cue_list_box.append(row)
            self._rows.append(row)
            self._rows_by_index[idx] = row

        self._sync_show_more_row(remaining)
        self.cue_list_box.set_visible(bool(total))

        has_items = bool(total)
        self.previous_button.set_sensitive(has_items)
        self.next_button.set_sensitive(has_items)
        self._sync_selection_bar()
        self._sync_current_highlight()

    def _sync_current_highlight(self) -> None:
        if self._last_accent_row is not None:
            self._last_accent_row.remove_css_class("accent")
            self._last_accent_row = None

        if self._current_index is not None:
            row = self._rows_by_index.get(self._current_index)
            if row is not None:
                row.add_css_class("accent")
                self._last_accent_row = row

    def _on_cue_row_activated(self, _listbox, row) -> None:
        if row is self._show_more_row:
            return
        cue_index = getattr(row, "cue_index", None)
        if cue_index is None:
            return
        self._before_action()
        self._current_index = cue_index
        self._sync_current_highlight()
        if callable(self.on_select):
            self.on_select(cue_index)

    def _on_revert_cue_clicked(self, cue_index: int) -> None:
        if self._running:
            return
        self._before_action()
        if callable(self.on_revert_cue):
            self.on_revert_cue(cue_index)

    def _navigate(self, offset: int) -> None:
        if not self._filtered_indices:
            return
        self._before_action()
        if self._current_index in self._filtered_indices:
            pos = self._filtered_indices.index(self._current_index)
            new_pos = (pos + offset) % len(self._filtered_indices)
        else:
            new_pos = 0 if offset >= 0 else len(self._filtered_indices) - 1

        target_index = self._filtered_indices[new_pos]
        self._ensure_rendered_through(new_pos)
        self._current_index = target_index
        self._sync_current_highlight()
        if callable(self.on_select):
            self.on_select(target_index)
