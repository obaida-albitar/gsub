"""Atomic, snapshot-based undo for operations spanning several batch files."""

from copy import deepcopy
from dataclasses import dataclass
from typing import Optional

from gsub.batch_logic import (
    apply_resolution,
    apply_style_properties,
    assign_entry_style,
    convert_document_format,
    count_clamped_entries,
    replace_extension_for_format,
)
from gsub.commands.command import Command, CompositeCommand
from gsub.models import SubtitleDocument, SubtitleFormat, TimeCode


@dataclass
class _DocumentSnapshot:
    format: SubtitleFormat
    entries: list
    styles: list
    metadata: dict
    script_info_order: list
    script_info_comments: list
    aegisub_project_garbage: dict
    extra_sections: dict

    @classmethod
    def capture(cls, doc: SubtitleDocument) -> "_DocumentSnapshot":
        return cls(
            format=doc.format,
            entries=deepcopy(doc.entries),
            styles=deepcopy(doc.styles),
            metadata=deepcopy(doc.metadata),
            script_info_order=list(doc.script_info_order),
            script_info_comments=list(doc.script_info_comments),
            aegisub_project_garbage=deepcopy(doc.aegisub_project_garbage),
            extra_sections=deepcopy(doc.extra_sections),
        )

    def apply_to(self, doc: SubtitleDocument) -> None:
        doc.format = self.format
        doc.entries[:] = deepcopy(self.entries)
        doc.styles[:] = deepcopy(self.styles)
        doc.metadata = deepcopy(self.metadata)
        doc.script_info_order = list(self.script_info_order)
        doc.script_info_comments = list(self.script_info_comments)
        doc.aegisub_project_garbage = deepcopy(self.aegisub_project_garbage)
        doc.extra_sections = deepcopy(self.extra_sections)


@dataclass
class _ItemSnapshot:
    item: object
    before_times: list[tuple[int, int]] | None
    after_times: list[tuple[int, int]] | None
    before_metadata: dict | None
    after_metadata: dict | None
    before_styles: list | None
    after_styles: list | None
    before_entry_styles: list[Optional[str]] | None
    after_entry_styles: list[Optional[str]] | None
    before_doc_snapshot: _DocumentSnapshot | None
    after_doc_snapshot: _DocumentSnapshot | None
    before_doc_modified: bool
    before_item_modified: bool
    before_file_path: Optional[str] = None
    after_file_path: Optional[str] = None
    clamped_count: int = 0


class BatchOperationsCommand(Command):
    """Apply one set of operations as a single undo step.

    Items only need ``document`` and ``modified`` attributes; this module
    deliberately does not import GTK. All work is prepared on lightweight
    copies before touching any live document, avoiding full-entry deepcopies
    when entries are untouched. Timing snapshots restore values clamped at
    zero exactly, which cannot be achieved by applying an inverse time shift.
    """

    def __init__(
        self,
        items,
        *,
        offset_ms=None,
        resolution=None,
        target_styles=(),
        style_properties=None,
        assign_style: Optional[str] = None,
        target_format: Optional[SubtitleFormat] = None,
    ):
        self._changes: list[_ItemSnapshot] = []
        seen = set()
        names = tuple(target_styles)
        if offset_ms is not None:
            # Validate numeric offset up front even if a document has no entries.
            _ = 0 + offset_ms
        for item in items:
            doc = item.document
            if id(doc) in seen:
                continue
            seen.add(id(doc))

            converting = target_format is not None and target_format != doc.format
            if converting:
                before_file_path = getattr(item, "file_path", None) or doc.file_path
                after_file_path = replace_extension_for_format(before_file_path, target_format)
                before_doc_snap = _DocumentSnapshot.capture(doc)
                work_doc = convert_document_format(doc, target_format)
                clamped_count = (
                    count_clamped_entries(work_doc, offset_ms)
                    if offset_ms is not None and offset_ms < 0
                    else 0
                )
                if offset_ms is not None:
                    for entry in work_doc.entries:
                        new_start = max(0, entry.start_time.total_milliseconds + offset_ms)
                        new_end = max(0, entry.end_time.total_milliseconds + offset_ms)
                        entry.start_time = TimeCode.from_milliseconds(new_start)
                        entry.end_time = TimeCode.from_milliseconds(new_end)
                if resolution is not None:
                    apply_resolution(work_doc, *resolution)
                if style_properties:
                    apply_style_properties(work_doc, names, style_properties)
                if assign_style:
                    assign_entry_style(work_doc, assign_style)
                after_doc_snap = _DocumentSnapshot.capture(work_doc)
                self._changes.append(_ItemSnapshot(
                    item=item,
                    before_times=None,
                    after_times=None,
                    before_metadata=None,
                    after_metadata=None,
                    before_styles=None,
                    after_styles=None,
                    before_entry_styles=None,
                    after_entry_styles=None,
                    before_doc_snapshot=before_doc_snap,
                    after_doc_snapshot=after_doc_snap,
                    before_doc_modified=doc.modified,
                    before_item_modified=item.modified,
                    before_file_path=before_file_path,
                    after_file_path=after_file_path,
                    clamped_count=clamped_count,
                ))
                continue

            clamped_count = (
                count_clamped_entries(doc, offset_ms)
                if offset_ms is not None and offset_ms < 0
                else 0
            )

            before_times = None
            after_times = None
            if offset_ms is not None:
                orig_times = []
                shifted_times = []
                timings_changed = False
                for entry in doc.entries:
                    old_start = entry.start_time.total_milliseconds
                    old_end = entry.end_time.total_milliseconds
                    new_start = max(0, old_start + offset_ms)
                    new_end = max(0, old_end + offset_ms)
                    if new_start != old_start or new_end != old_end:
                        timings_changed = True
                    orig_times.append((old_start, old_end))
                    shifted_times.append((new_start, new_end))
                if timings_changed:
                    before_times = orig_times
                    after_times = shifted_times

            before_metadata = None
            after_metadata = None
            before_styles = None
            after_styles = None
            if resolution is not None or style_properties:
                orig_metadata = deepcopy(doc.metadata) if resolution is not None else {}
                orig_styles = deepcopy(doc.styles) if style_properties else []
                scratch = SubtitleDocument(
                    format=doc.format,
                    metadata=deepcopy(orig_metadata),
                    styles=deepcopy(orig_styles),
                )
                if resolution is not None:
                    apply_resolution(scratch, *resolution)
                    if scratch.metadata != orig_metadata:
                        before_metadata = orig_metadata
                        after_metadata = scratch.metadata
                if style_properties:
                    apply_style_properties(scratch, names, style_properties)
                    if scratch.styles != orig_styles:
                        before_styles = orig_styles
                        after_styles = scratch.styles

            before_entry_styles = None
            after_entry_styles = None
            if assign_style and doc.format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
                orig_entry_styles = [entry.style for entry in doc.entries]
                if any(s != assign_style for s in orig_entry_styles):
                    before_entry_styles = orig_entry_styles
                    after_entry_styles = [assign_style] * len(orig_entry_styles)

            if (before_times is None
                    and before_metadata is None
                    and before_styles is None
                    and before_entry_styles is None):
                continue

            self._changes.append(_ItemSnapshot(
                item=item,
                before_times=before_times,
                after_times=after_times,
                before_metadata=before_metadata,
                after_metadata=after_metadata,
                before_styles=before_styles,
                after_styles=after_styles,
                before_entry_styles=before_entry_styles,
                after_entry_styles=after_entry_styles,
                before_doc_snapshot=None,
                after_doc_snapshot=None,
                before_doc_modified=doc.modified,
                before_item_modified=item.modified,
                clamped_count=clamped_count,
            ))

    @property
    def changed(self):
        return bool(self._changes)

    @property
    def changed_count(self):
        return len(self._changes)

    def clamped_details(self) -> list[tuple[object, int]]:
        """Return ``[(item, clamped_entry_count), ...]`` for files clamped at 0."""
        return [
            (snap.item, snap.clamped_count)
            for snap in self._changes
            if snap.clamped_count > 0
        ]

    def references_item(self, item) -> bool:
        """Return True if this command holds a snapshot for ``item``."""
        target_doc = getattr(item, "document", None)
        return any(
            snap.item is item or (target_doc is not None and snap.item.document is target_doc)
            for snap in self._changes
        )

    def remove_item_snapshots(self, removed_items) -> bool:
        """Prune snapshots belonging to ``removed_items``.

        Returns True if at least one file snapshot remains in this command.
        """
        removed_ids = {id(it) for it in removed_items}
        removed_doc_ids = {
            id(it.document) for it in removed_items if hasattr(it, "document")
        }
        self._changes = [
            snap
            for snap in self._changes
            if id(snap.item) not in removed_ids
            and id(snap.item.document) not in removed_doc_ids
        ]
        return bool(self._changes)

    @staticmethod
    def _apply_times(entries, times):
        from_ms = TimeCode.from_milliseconds
        for entry, (start_ms, end_ms) in zip(entries, times):
            entry.start_time = from_ms(start_ms)
            entry.end_time = from_ms(end_ms)

    @staticmethod
    def _apply_entry_styles(entries, styles):
        for entry, style_name in zip(entries, styles):
            entry.style = style_name

    def execute(self):
        for snap in self._changes:
            doc = snap.item.document
            if snap.after_doc_snapshot is not None:
                snap.after_doc_snapshot.apply_to(doc)
                doc.file_path = snap.after_file_path
                if hasattr(snap.item, "file_path"):
                    snap.item.file_path = snap.after_file_path
            else:
                if snap.after_times is not None:
                    self._apply_times(doc.entries, snap.after_times)
                if snap.after_metadata is not None:
                    doc.metadata = deepcopy(snap.after_metadata)
                if snap.after_styles is not None:
                    doc.styles = deepcopy(snap.after_styles)
                if snap.after_entry_styles is not None:
                    self._apply_entry_styles(doc.entries, snap.after_entry_styles)
            doc.modified = True
            snap.item.modified = True

    def undo(self):
        for snap in self._changes:
            doc = snap.item.document
            if snap.before_doc_snapshot is not None:
                snap.before_doc_snapshot.apply_to(doc)
                doc.file_path = snap.before_file_path
                if hasattr(snap.item, "file_path"):
                    snap.item.file_path = snap.before_file_path
            else:
                if snap.before_times is not None:
                    self._apply_times(doc.entries, snap.before_times)
                if snap.before_metadata is not None:
                    doc.metadata = deepcopy(snap.before_metadata)
                if snap.before_styles is not None:
                    doc.styles = deepcopy(snap.before_styles)
                if snap.before_entry_styles is not None:
                    self._apply_entry_styles(doc.entries, snap.before_entry_styles)
            doc.modified = snap.before_doc_modified
            snap.item.modified = snap.before_item_modified

    def description(self):
        count = self.changed_count
        return f"Apply batch operations to {count} file{'s' if count != 1 else ''}"


def _command_references_docs(cmd, doc_ids: set[int]) -> bool:
    if isinstance(cmd, BatchOperationsCommand):
        return any(id(snap.item.document) in doc_ids for snap in cmd._changes)
    doc = getattr(cmd, "document", None)
    if doc is not None and id(doc) in doc_ids:
        return True
    children = getattr(cmd, "_commands", None)
    if children:
        return any(_command_references_docs(child, doc_ids) for child in children)
    return False


def _prune_composite(
    cmd: CompositeCommand, removed_items: list, doc_ids: set[int]
) -> bool:
    remaining = []
    for child in cmd._commands:
        if callable(getattr(child, "remove_item_snapshots", None)):
            if child.remove_item_snapshots(removed_items):
                remaining.append(child)
        elif isinstance(child, CompositeCommand):
            if _prune_composite(child, removed_items, doc_ids):
                remaining.append(child)
        elif not _command_references_docs(child, doc_ids):
            remaining.append(child)
    cmd._commands = remaining
    return bool(remaining)


def prune_batch_history(command_manager, removed_items) -> None:
    """Prune snapshots for ``removed_items`` from ``command_manager`` without clearing unrelated history."""
    removed_list = list(removed_items)
    if not removed_list:
        return
    removed_doc_ids = {
        id(it.document) for it in removed_list if hasattr(it, "document")
    }

    def _filter_stack(stack: list) -> list:
        kept = []
        for cmd in stack:
            if callable(getattr(cmd, "remove_item_snapshots", None)):
                if cmd.remove_item_snapshots(removed_list):
                    kept.append(cmd)
            elif isinstance(cmd, CompositeCommand):
                if _prune_composite(cmd, removed_list, removed_doc_ids):
                    kept.append(cmd)
            elif not _command_references_docs(cmd, removed_doc_ids):
                kept.append(cmd)
        return kept

    command_manager._undo_stack = _filter_stack(command_manager._undo_stack)
    command_manager._redo_stack = _filter_stack(command_manager._redo_stack)
    command_manager.reset_coalesce()
