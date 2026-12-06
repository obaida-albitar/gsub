"""Atomic, snapshot-based undo for operations spanning several batch files."""

from copy import deepcopy
from dataclasses import dataclass

from gsub.batch_logic import apply_resolution, apply_style_properties
from gsub.commands.command import Command
from gsub.models import SubtitleDocument, TimeCode


@dataclass
class _ItemSnapshot:
    item: object
    before_times: list[tuple[int, int]] | None
    after_times: list[tuple[int, int]] | None
    before_metadata: dict | None
    after_metadata: dict | None
    before_styles: list | None
    after_styles: list | None
    before_doc_modified: bool
    before_item_modified: bool


class BatchOperationsCommand(Command):
    """Apply one set of operations as a single undo step.

    Items only need ``document`` and ``modified`` attributes; this module
    deliberately does not import GTK. All work is prepared on lightweight
    copies before touching any live document, avoiding full-entry deepcopies
    when entries are untouched. Timing snapshots restore values clamped at
    zero exactly, which cannot be achieved by applying an inverse time shift.
    """

    def __init__(self, items, *, offset_ms=None, resolution=None,
                 target_styles=(), style_properties=None):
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

            if (before_times is None
                    and before_metadata is None
                    and before_styles is None):
                continue

            self._changes.append(_ItemSnapshot(
                item=item,
                before_times=before_times,
                after_times=after_times,
                before_metadata=before_metadata,
                after_metadata=after_metadata,
                before_styles=before_styles,
                after_styles=after_styles,
                before_doc_modified=doc.modified,
                before_item_modified=item.modified,
            ))

    @property
    def changed(self):
        return bool(self._changes)

    @property
    def changed_count(self):
        return len(self._changes)

    @staticmethod
    def _apply_times(entries, times):
        from_ms = TimeCode.from_milliseconds
        for entry, (start_ms, end_ms) in zip(entries, times):
            entry.start_time = from_ms(start_ms)
            entry.end_time = from_ms(end_ms)

    def execute(self):
        for snap in self._changes:
            doc = snap.item.document
            if snap.after_times is not None:
                self._apply_times(doc.entries, snap.after_times)
            if snap.after_metadata is not None:
                doc.metadata = deepcopy(snap.after_metadata)
            if snap.after_styles is not None:
                doc.styles = deepcopy(snap.after_styles)
            doc.modified = True
            snap.item.modified = True

    def undo(self):
        for snap in self._changes:
            doc = snap.item.document
            if snap.before_times is not None:
                self._apply_times(doc.entries, snap.before_times)
            if snap.before_metadata is not None:
                doc.metadata = deepcopy(snap.before_metadata)
            if snap.before_styles is not None:
                doc.styles = deepcopy(snap.before_styles)
            doc.modified = snap.before_doc_modified
            snap.item.modified = snap.before_item_modified

    def description(self):
        count = self.changed_count
        return f"Apply batch operations to {count} file{'s' if count != 1 else ''}"
