"""Undoable commands for applying single-document and batch subtitle translations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

from gsub.commands.command import Command
from gsub.models import SubtitleDocument, SubtitleFormat
from gsub.translation.models import TranslationRunResult

_ASS_FORMATS = (SubtitleFormat.ASS, SubtitleFormat.SSA)


class TranslateEntriesCommand(Command):
    """Apply translated cue texts and optional ASS RTL style encodings as one undo step."""

    def __init__(
        self,
        document: SubtitleDocument,
        translations: dict[int, str],
        *,
        rtl_style_names: Optional[Iterable[str]] = None,
        description: Optional[str] = None,
    ) -> None:
        self.document = document
        self._text_changes: dict[int, tuple[str, str]] = {}
        self._style_encoding_changes: dict[str, tuple[int, int]] = {}

        entry_count = len(document.entries)
        for idx in sorted(translations):
            if 0 <= idx < entry_count:
                old_text = document.entries[idx].text
                new_text = translations[idx]
                if new_text != old_text:
                    self._text_changes[idx] = (old_text, new_text)

        if rtl_style_names and document.format in _ASS_FORMATS:
            seen_names: set[str] = set()
            for style_name in rtl_style_names:
                if style_name in seen_names:
                    continue
                seen_names.add(style_name)
                style = document.get_style_by_name(style_name)
                if style is not None and style.encoding != -1:
                    self._style_encoding_changes[style.name] = (style.encoding, -1)

        if description:
            self._description = description
        else:
            count = len(self._text_changes)
            if count == 1:
                self._description = "Translate 1 subtitle"
            elif count > 1:
                self._description = f"Translate {count} subtitles"
            elif self._style_encoding_changes:
                self._description = "Update ASS RTL style encoding"
            else:
                self._description = "Translate subtitles"

    @property
    def changed(self) -> bool:
        return bool(self._text_changes or self._style_encoding_changes)

    @property
    def applied_count(self) -> int:
        return len(self._text_changes)

    @property
    def changed_indices(self) -> list[int]:
        return sorted(self._text_changes.keys())

    @property
    def updated_style_names(self) -> list[str]:
        return list(self._style_encoding_changes.keys())

    def execute(self) -> None:
        if not self.changed:
            return
        entry_count = len(self.document.entries)
        for idx, (_old_text, new_text) in self._text_changes.items():
            if 0 <= idx < entry_count:
                self.document.entries[idx].text = new_text
        for style_name, (_old_enc, new_enc) in self._style_encoding_changes.items():
            style = self.document.get_style_by_name(style_name)
            if style is not None:
                style.encoding = new_enc
        self.document.modified = True

    def undo(self) -> None:
        if not self.changed:
            return
        entry_count = len(self.document.entries)
        for idx, (old_text, _new_text) in self._text_changes.items():
            if 0 <= idx < entry_count:
                self.document.entries[idx].text = old_text
        for style_name, (old_enc, _new_enc) in self._style_encoding_changes.items():
            style = self.document.get_style_by_name(style_name)
            if style is not None:
                style.encoding = old_enc
        self.document.modified = True

    def description(self) -> str:
        return self._description


@dataclass
class _BatchTranslateChange:
    item: object
    command: TranslateEntriesCommand
    before_doc_modified: bool
    before_item_modified: bool


class BatchTranslateCommand(Command):
    """Apply translations across multiple batch files as a single undo step.

    Follows :class:`gsub.commands.batch_commands.BatchOperationsCommand`
    conventions: each ``item`` only needs ``document`` and ``modified``
    attributes, and ``_commands`` mirrors per-document child commands so
    :func:`gsub.commands.batch_commands.prune_batch_history` works seamlessly.
    """

    def __init__(
        self,
        item_results,
        *,
        description: Optional[str] = None,
    ) -> None:
        self._changes: list[_BatchTranslateChange] = []
        self._commands: list[TranslateEntriesCommand] = []
        self._custom_description = description

        entries = (
            list(item_results.items())
            if isinstance(item_results, dict)
            else list(item_results)
        )
        seen_docs: set[int] = set()

        for entry in entries:
            if len(entry) == 2:
                item, payload = entry
                if isinstance(payload, TranslationRunResult):
                    translations = payload.translations
                    rtl_styles = payload.rtl_style_names
                else:
                    translations = payload
                    rtl_styles = ()
            elif len(entry) == 3:
                item, translations, rtl_styles = entry
            else:
                raise ValueError(
                    "Each batch translation entry must be (item, result_or_translations) "
                    "or (item, translations, rtl_style_names)."
                )

            doc = item.document
            if id(doc) in seen_docs:
                continue
            seen_docs.add(id(doc))

            cmd = TranslateEntriesCommand(
                doc,
                translations,
                rtl_style_names=rtl_styles,
            )
            if not cmd.changed:
                continue

            self._changes.append(
                _BatchTranslateChange(
                    item=item,
                    command=cmd,
                    before_doc_modified=doc.modified,
                    before_item_modified=bool(getattr(item, "modified", False)),
                )
            )
            self._commands.append(cmd)

    @property
    def changed(self) -> bool:
        return bool(self._changes)

    @property
    def changed_count(self) -> int:
        return len(self._changes)

    @property
    def applied_count(self) -> int:
        return sum(change.command.applied_count for change in self._changes)

    def references_item(self, item) -> bool:
        """Return True if this command holds changes for ``item``."""
        target_doc = getattr(item, "document", None)
        return any(
            change.item is item
            or (target_doc is not None and change.item.document is target_doc)
            for change in self._changes
        )

    def remove_item_snapshots(self, removed_items) -> bool:
        """Prune changes belonging to ``removed_items``.

        Returns True if at least one file change remains in this command.
        """
        removed_ids = {id(it) for it in removed_items}
        removed_doc_ids = {
            id(it.document) for it in removed_items if hasattr(it, "document")
        }
        self._changes = [
            change
            for change in self._changes
            if id(change.item) not in removed_ids
            and id(change.item.document) not in removed_doc_ids
        ]
        self._commands = [change.command for change in self._changes]
        return bool(self._changes)

    def execute(self) -> None:
        for change in self._changes:
            change.command.execute()
            change.item.document.modified = True
            if hasattr(change.item, "modified"):
                change.item.modified = True

    def undo(self) -> None:
        for change in reversed(self._changes):
            was_saved = not change.item.document.modified or (
                hasattr(change.item, "modified") and not change.item.modified
            )
            change.command.undo()
            if was_saved:
                change.item.document.modified = True
                if hasattr(change.item, "modified"):
                    change.item.modified = True
            else:
                change.item.document.modified = change.before_doc_modified
                if hasattr(change.item, "modified"):
                    change.item.modified = change.before_item_modified

    def description(self) -> str:
        if self._custom_description:
            return self._custom_description
        count = self.changed_count
        return f"Translate {count} file{'s' if count != 1 else ''}"
