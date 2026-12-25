"""Translation session state, document translation orchestration, and filename helpers."""

from __future__ import annotations

import os
import threading
from typing import Callable, Iterable, Optional

from gsub.models import SubtitleDocument, SubtitleFormat
from gsub.parsers.ass_validator import find_styles_needing_rtl_encoding
from gsub.quality import visible_text
from gsub.translation.markup import (
    ProtectedText,
    is_translatable_cue,
    post_process_rtl,
    protect_markup,
    restore_markup,
)
from gsub.translation.models import (
    AuthError,
    CueInput,
    CueStatus,
    LANGUAGES,
    TranslationCancelledError,
    TranslationError,
    TranslationProgress,
    TranslationRunResult,
    TranslationSettings,
    is_rtl_language,
)
from gsub.translation.providers import get_provider
from gsub.translation.secrets import SecretStore

_ASS_FORMATS = (SubtitleFormat.ASS, SubtitleFormat.SSA)
_FORMAT_EXTENSIONS: dict[SubtitleFormat, str] = {
    SubtitleFormat.SRT: ".srt",
    SubtitleFormat.ASS: ".ass",
    SubtitleFormat.SSA: ".ssa",
    SubtitleFormat.VTT: ".vtt",
}

# Known language suffix tokens that may be safely replaced by suggest_translated_filename.
_KNOWN_LANG_SUFFIXES: frozenset[str] = frozenset(
    {code.lower() for code, _name in LANGUAGES}
    | {code.lower().replace("-", "_") for code, _name in LANGUAGES}
    | {
        "en-us", "en-gb", "en_us", "en_gb",
        "pt-pt", "pt_pt", "pt_br",
        "zh", "zh-cn", "zh-tw", "zh_cn", "zh_tw",
        "es-es", "es-mx", "es-419", "fr-fr", "fr-ca", "de-de", "ar-sa", "ar-eg",
        "iw", "nb", "nn", "fil",
        # Common ISO 639-2 / 639-3 subtitle language tags
        "eng", "ara", "zho", "chi", "fra", "fre", "deu", "ger", "spa", "ita",
        "jpn", "kor", "por", "rus", "tur", "fas", "per", "heb", "urd", "hin",
        "ind", "nld", "dut", "pol", "swe", "ukr", "vie", "tha", "ell", "gre",
        "ces", "cze", "ron", "rum", "hun", "dan", "fin", "nor", "nob", "msa",
        "may", "ben", "tam", "bul", "hrv", "srp", "slk", "slo", "slv", "cat",
        "tgl",
    }
)


class TranslationSession:
    """Tracks original reference text and per-cue translation status for a document.

    Keyed primarily by entry object identity (``id(entry)``) with a 0-based
    index fallback so cue edits, insertions, and deletions keep references intact.
    """

    def __init__(self) -> None:
        self._originals_by_id: dict[int, str] = {}
        self._originals_by_index: dict[int, str] = {}
        self._status_by_id: dict[int, CueStatus] = {}
        self._errors_by_id: dict[int, str] = {}
        self._active: bool = False
        self._reference_path: Optional[str] = None

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def reference_path(self) -> Optional[str]:
        return self._reference_path

    def clear(self) -> None:
        """Reset all reference text, statuses, and errors."""
        self._originals_by_id.clear()
        self._originals_by_index.clear()
        self._status_by_id.clear()
        self._errors_by_id.clear()
        self._active = False
        self._reference_path = None

    def snapshot_document(
        self,
        document: SubtitleDocument,
        *,
        preserve_existing: bool = True,
    ) -> None:
        """Snapshot ``document`` cues as original reference text.

        When ``preserve_existing=True`` (default), cues already tracked in this
        session keep their previously snapshotted original text and status,
        while newly added cues are snapshotted as ``CueStatus.UNTRANSLATED``.
        """
        if not preserve_existing:
            self._originals_by_id.clear()
            self._originals_by_index.clear()
            self._status_by_id.clear()
            self._errors_by_id.clear()

        new_by_index: dict[int, str] = {}
        for idx, entry in enumerate(document.entries):
            eid = id(entry)
            if preserve_existing and eid in self._originals_by_id:
                orig = self._originals_by_id[eid]
            else:
                orig = entry.text
                self._originals_by_id[eid] = orig
                self._status_by_id.setdefault(eid, CueStatus.UNTRANSLATED)
            new_by_index[idx] = orig

        self._originals_by_index = new_by_index
        self._active = True
        if not preserve_existing:
            self._reference_path = None

    def load_external_reference(
        self,
        document: SubtitleDocument,
        ref_document: SubtitleDocument,
        ref_path: Optional[str] = None,
    ) -> None:
        """Align cues from an external ``ref_document`` onto ``document``.

        Uses exact 1:1 index alignment when both documents have the same cue
        count, and best timestamp overlap (or nearest cue by time distance)
        otherwise.
        """
        self._originals_by_id.clear()
        self._originals_by_index.clear()
        self._status_by_id.clear()
        self._errors_by_id.clear()
        self._active = True
        self._reference_path = ref_path

        doc_entries = document.entries
        ref_entries = ref_document.entries
        if not doc_entries or not ref_entries:
            return

        if len(doc_entries) == len(ref_entries):
            for idx, (entry, ref_entry) in enumerate(zip(doc_entries, ref_entries)):
                eid = id(entry)
                self._originals_by_id[eid] = ref_entry.text
                self._originals_by_index[idx] = ref_entry.text
                self._status_by_id[eid] = CueStatus.UNTRANSLATED
            return

        ref_spans = [
            (
                r.start_time.total_milliseconds,
                r.end_time.total_milliseconds,
                (r.start_time.total_milliseconds + r.end_time.total_milliseconds) / 2.0,
                r.text,
            )
            for r in ref_entries
        ]

        for idx, entry in enumerate(doc_entries):
            e_start = entry.start_time.total_milliseconds
            e_end = entry.end_time.total_milliseconds
            e_mid = (e_start + e_end) / 2.0

            best_overlap = 0
            best_overlap_mid_diff = float("inf")
            best_overlap_text: Optional[str] = None

            best_dist = float("inf")
            best_dist_mid_diff = float("inf")
            best_near_text = ref_spans[0][3]

            for r_start, r_end, r_mid, r_text in ref_spans:
                overlap = min(e_end, r_end) - max(e_start, r_start)
                mid_diff = abs(e_mid - r_mid)
                if overlap > 0:
                    if overlap > best_overlap or (
                        overlap == best_overlap and mid_diff < best_overlap_mid_diff
                    ):
                        best_overlap = overlap
                        best_overlap_mid_diff = mid_diff
                        best_overlap_text = r_text
                elif best_overlap == 0:
                    dist = max(0, r_start - e_end, e_start - r_end)
                    if dist < best_dist or (
                        dist == best_dist and mid_diff < best_dist_mid_diff
                    ):
                        best_dist = dist
                        best_dist_mid_diff = mid_diff
                        best_near_text = r_text

            chosen = best_overlap_text if best_overlap_text is not None else best_near_text
            eid = id(entry)
            self._originals_by_id[eid] = chosen
            self._originals_by_index[idx] = chosen
            self._status_by_id[eid] = CueStatus.UNTRANSLATED

    def get_original_text(self, entry, index: Optional[int] = None) -> Optional[str]:
        """Return original reference text for ``entry`` (with optional index fallback)."""
        if entry is not None:
            eid = id(entry)
            if eid in self._originals_by_id:
                return self._originals_by_id[eid]
        if index is not None and index in self._originals_by_index:
            return self._originals_by_index[index]
        return None

    def get_status(self, entry) -> CueStatus:
        """Return the :class:`CueStatus` for ``entry``."""
        if entry is None:
            return CueStatus.UNTRANSLATED
        return self._status_by_id.get(id(entry), CueStatus.UNTRANSLATED)

    def get_error(self, entry) -> str:
        """Return the last error or skip message for ``entry``, or ``""``."""
        if entry is None:
            return ""
        return self._errors_by_id.get(id(entry), "")

    def mark_translated(self, entry) -> None:
        eid = id(entry)
        self._status_by_id[eid] = CueStatus.TRANSLATED
        self._errors_by_id.pop(eid, None)

    def mark_edited(self, entry) -> None:
        eid = id(entry)
        self._status_by_id[eid] = CueStatus.EDITED
        self._errors_by_id.pop(eid, None)

    def mark_failed(self, entry, error: str) -> None:
        eid = id(entry)
        self._status_by_id[eid] = CueStatus.FAILED
        self._errors_by_id[eid] = str(error)

    def mark_skipped(self, entry, reason: str = "") -> None:
        eid = id(entry)
        self._status_by_id[eid] = CueStatus.SKIPPED
        if reason:
            self._errors_by_id[eid] = str(reason)
        else:
            self._errors_by_id.pop(eid, None)

    def mark_reverted(self, entry) -> None:
        eid = id(entry)
        self._status_by_id[eid] = CueStatus.UNTRANSLATED
        self._errors_by_id.pop(eid, None)

    def counts(self, document: SubtitleDocument) -> dict[CueStatus, int]:
        """Return per-status cue counts across ``document.entries``."""
        result = {status: 0 for status in CueStatus}
        for entry in document.entries:
            result[self.get_status(entry)] += 1
        return result


class TranslationService:
    """High-level orchestration service for translating subtitle documents."""

    def __init__(self, secret_store: Optional[SecretStore] = None) -> None:
        self._secret_store = secret_store

    @staticmethod
    def _collect_context(
        visible_lines: list[Optional[str]],
        idx: int,
        window: int = 2,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        before: list[str] = []
        pos = idx - 1
        while pos >= 0 and len(before) < window:
            line = visible_lines[pos]
            if line:
                before.append(line)
            pos -= 1
        before.reverse()

        after: list[str] = []
        pos = idx + 1
        total = len(visible_lines)
        while pos < total and len(after) < window:
            line = visible_lines[pos]
            if line:
                after.append(line)
            pos += 1

        return tuple(before), tuple(after)

    def translate_document(
        self,
        document: SubtitleDocument,
        settings: TranslationSettings,
        *,
        indices: Optional[Iterable[int]] = None,
        secret_store: Optional[SecretStore] = None,
        api_key: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
        on_batch_done: Optional[Callable[[dict[int, str], dict[int, str]], None]] = None,
        on_progress: Optional[Callable[[TranslationProgress], None]] = None,
    ) -> TranslationRunResult:
        """Translate ``document`` (or selected ``indices``) without mutating ``document``.

        Applies markup protection, sliding context (2 visible lines before and
        after), chunked provider calls, markup restoration, optional RTL polish,
        clean cancellation between batches, and ASS RTL style detection.
        """
        provider = get_provider(settings.provider)

        if api_key is None:
            store = secret_store or self._secret_store or SecretStore()
            resolved_key, _source = store.get_api_key(settings.provider)
        else:
            resolved_key = api_key

        if provider.requires_api_key(settings) and not (resolved_key or "").strip():
            raise AuthError(f"API key is required for {provider.display_name}.")

        result = TranslationRunResult()
        entries = list(document.entries)
        styles = list(document.styles)
        n = len(entries)
        if indices is None:
            target_indices = list(range(n))
        else:
            target_indices = sorted({i for i in indices if 0 <= i < n})

        fmt = document.format
        visible_lines: list[Optional[str]] = []
        for entry in entries:
            if settings.skip_comments and getattr(entry, "is_comment", False):
                visible_lines.append(None)
                continue
            vis = visible_text(entry.text, fmt).strip()
            visible_lines.append(vis if vis else None)

        work_items: list[tuple[int, CueInput, ProtectedText]] = []
        for idx in target_indices:
            entry = entries[idx]
            ok, reason = is_translatable_cue(
                entry, fmt, skip_comments=settings.skip_comments
            )
            if not ok:
                result.skipped[idx] = reason
                continue
            protected = protect_markup(entry.text, fmt)
            ctx_before, ctx_after = self._collect_context(visible_lines, idx, window=2)
            cue_input = CueInput(
                index=idx,
                text=protected.text,
                actor=entry.actor or "",
                style=entry.style or "",
                context_before=ctx_before,
                context_after=ctx_after,
            )
            work_items.append((idx, cue_input, protected))

        batch_size = max(1, settings.batch_size)
        batches = [
            work_items[i : i + batch_size] for i in range(0, len(work_items), batch_size)
        ]
        total = len(work_items)
        total_batches = len(batches)

        if total == 0:
            if on_progress is not None:
                on_progress(
                    TranslationProgress(
                        completed=0,
                        total=0,
                        failed=0,
                        skipped=len(result.skipped),
                        current_batch=0,
                        total_batches=0,
                        message="Nothing to translate.",
                    )
                )
            return result

        rtl_target = settings.apply_rtl_polish and is_rtl_language(
            settings.target_language
        )

        for batch_num, batch in enumerate(batches, start=1):
            if cancel_event is not None and cancel_event.is_set():
                result.cancelled = True
                break

            if on_progress is not None:
                on_progress(
                    TranslationProgress(
                        completed=len(result.translations),
                        total=total,
                        failed=len(result.errors),
                        skipped=len(result.skipped),
                        current_batch=batch_num,
                        total_batches=total_batches,
                        message=f"Translating batch {batch_num} of {total_batches}…",
                    )
                )

            cue_inputs = [item[1] for item in batch]
            batch_translations: dict[int, str] = {}
            batch_errors: dict[int, str] = {}

            try:
                raw_translations = provider.translate_batch(
                    cue_inputs,
                    settings,
                    resolved_key,
                    cancel_event=cancel_event,
                )
            except TranslationCancelledError:
                result.cancelled = True
                break
            except AuthError:
                raise
            except TranslationError as exc:
                err_msg = str(exc)
                for idx, _cue_input, _protected in batch:
                    batch_errors[idx] = err_msg
                result.errors.update(batch_errors)
                if on_batch_done is not None:
                    on_batch_done({}, batch_errors)
            else:
                for idx, _cue_input, protected in batch:
                    if idx not in raw_translations:
                        batch_errors[idx] = (
                            "Provider did not return a translation for this subtitle."
                        )
                        continue
                    restored = restore_markup(raw_translations[idx], protected)
                    if rtl_target:
                        restored = post_process_rtl(
                            restored, fmt, settings.target_language
                        )
                    batch_translations[idx] = restored

                result.translations.update(batch_translations)
                result.errors.update(batch_errors)
                if on_batch_done is not None and (batch_translations or batch_errors):
                    on_batch_done(batch_translations, batch_errors)

            if on_progress is not None:
                on_progress(
                    TranslationProgress(
                        completed=len(result.translations),
                        total=total,
                        failed=len(result.errors),
                        skipped=len(result.skipped),
                        current_batch=batch_num,
                        total_batches=total_batches,
                        message=f"Completed batch {batch_num} of {total_batches}.",
                    )
                )

        if fmt in _ASS_FORMATS and rtl_target and result.translations:
            seen_styles: set[str] = set()
            rtl_styles: list[str] = []
            for idx in sorted(result.translations):
                entry = entries[idx]
                needed = find_styles_needing_rtl_encoding(
                    result.translations[idx],
                    entry.style,
                    styles,
                )
                for style_name in needed:
                    if style_name not in seen_styles:
                        seen_styles.add(style_name)
                        rtl_styles.append(style_name)
            result.rtl_style_names = rtl_styles

        return result


def suggest_translated_filename(
    file_path: Optional[str | os.PathLike[str]],
    target_lang: str,
    fmt: SubtitleFormat,
) -> str:
    """Suggest a translated output filename (basename) for ``file_path``.

    Examples:
    - ``movie.en.srt`` + ``"ar"`` -> ``movie.ar.srt``
    - ``movie.srt`` + ``"ar"`` -> ``movie.ar.srt``
    - ``None`` + ``"ar"`` -> ``subtitles.ar.srt``
    """
    ext = _FORMAT_EXTENSIONS.get(fmt, f".{fmt.value}")
    lang = (target_lang or "").strip().replace("/", "-").replace("\\", "-")
    if not lang:
        lang = "translated"

    if not file_path:
        return f"subtitles.{lang}{ext}"

    basename = os.path.basename(os.fspath(file_path))
    stem, _old_ext = os.path.splitext(basename)
    if not stem:
        return f"subtitles.{lang}{ext}"

    if "." in stem:
        prefix, suffix = stem.rsplit(".", 1)
        if prefix and suffix.lower() in _KNOWN_LANG_SUFFIXES:
            stem = prefix

    return f"{stem}.{lang}{ext}"
