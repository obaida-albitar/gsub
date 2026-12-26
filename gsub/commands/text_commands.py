"""Undoable split, merge, and reflow commands with localized entry snapshots."""

from copy import deepcopy

from gsub.commands.command import Command
from gsub.models import SubtitleDocument, TimeCode
from gsub.text_operations import is_ass, merge_texts, rebalance_text, split_text, visible_text


def _reindex_from(entries, start: int) -> None:
    """Update 1-based entry indices starting at ``start``."""
    for index in range(start, len(entries)):
        entries[index].index = index + 1


class SplitEntryCommand(Command):
    """Split a cue at its editor cursor and an optional video time (milliseconds)."""

    def __init__(self, document: SubtitleDocument, position: int,
                 text_offset: int, split_ms: int | None = None):
        self.document = document
        if not 0 <= position < len(document.entries):
            raise ValueError("Select a subtitle to split.")
        self.position = position
        original = deepcopy(document.entries[position])
        if is_ass(document.format) and original.effect.lower().startswith(("scroll", "banner")):
            raise ValueError("Scrolling ASS effects cannot be split without changing their appearance.")
        left_text, right_text = split_text(original.text, document.format, text_offset)
        start = original.start_time.total_milliseconds
        end = original.end_time.total_milliseconds
        # ASS timestamps serialize in centiseconds. Choose a split that remains
        # strictly between both serialized endpoints as well as in memory.
        step = 10 if is_ass(document.format) else 1
        first = (start // step + 1) * step
        last = ((end - 1) // step) * step
        if first > last:
            raise ValueError("This subtitle is too short to split into two positive durations.")
        if split_ms is None or not start < split_ms < end:
            left_count = len(visible_text(left_text, document.format).strip())
            right_count = len(visible_text(right_text, document.format).strip())
            split_ms = start + (end - start) * left_count / (left_count + right_count)
        cut = min(last, max(first, round(split_ms / step) * step))
        left, right = deepcopy(original), deepcopy(original)
        left.reset_tracking_id()
        right.reset_tracking_id()
        left.text, right.text = left_text, right_text
        left.end_time = TimeCode.from_milliseconds(cut)
        right.start_time = TimeCode.from_milliseconds(cut)
        self.split_ms = cut
        self._before_entry = original
        self._after_entries = (left, right)

    @property
    def changed(self) -> bool:
        return True

    def execute(self):
        left, right = self._after_entries
        self.document.entries[self.position:self.position + 1] = [
            deepcopy(left), deepcopy(right),
        ]
        _reindex_from(self.document.entries, self.position)
        self.document.modified = True

    def undo(self):
        self.document.entries[self.position:self.position + 2] = [
            deepcopy(self._before_entry),
        ]
        _reindex_from(self.document.entries, self.position)
        self.document.modified = True

    def description(self) -> str:
        return f"Split subtitle #{self.position + 1}"


class MergeEntriesCommand(Command):
    """Merge adjacent cues while retaining timing bounds and compatible metadata."""

    def __init__(self, document: SubtitleDocument, positions):
        self.document = document
        self.positions = sorted(set(positions))
        if len(self.positions) < 2:
            raise ValueError("Select at least two adjacent subtitles to merge.")
        first, last = self.positions[0], self.positions[-1]
        if first < 0 or last >= len(document.entries):
            raise ValueError("Select valid subtitles to merge.")
        if self.positions != list(range(first, last + 1)):
            raise ValueError("Select adjacent subtitles to merge.")
        entries = deepcopy(document.entries[first:last + 1])
        if is_ass(document.format):
            def metadata(entry):
                return (entry.style or "Default", entry.margin_l, entry.margin_r,
                        entry.margin_v, entry.layer, entry.actor, entry.effect)

            if any(metadata(entry) != metadata(entries[0]) for entry in entries[1:]):
                raise ValueError(
                    "ASS subtitles must have the same style, speaker, layer, margins, "
                    "and effect to merge without losing their formatting."
                )
            if any(entry.effect.lower().startswith(("scroll", "banner")) for entry in entries):
                raise ValueError("Scrolling ASS effects cannot be merged safely.")
        merged = deepcopy(entries[0])
        merged.reset_tracking_id()
        merged.text = merge_texts([entry.text for entry in entries], document.format)
        merged.start_time = deepcopy(min(entries, key=lambda e: e.start_time.total_milliseconds).start_time)
        merged.end_time = deepcopy(max(entries, key=lambda e: e.end_time.total_milliseconds).end_time)
        if merged.duration_ms <= 0:
            raise ValueError("The merged subtitle must have a positive duration.")
        self._first = first
        self._last = last
        self._before_entries = entries
        self._merged = merged

    @property
    def changed(self) -> bool:
        return True

    def execute(self):
        self.document.entries[self._first:self._last + 1] = [deepcopy(self._merged)]
        _reindex_from(self.document.entries, self._first)
        self.document.modified = True

    def undo(self):
        self.document.entries[self._first:self._first + 1] = deepcopy(self._before_entries)
        _reindex_from(self.document.entries, self._first)
        self.document.modified = True

    def description(self) -> str:
        return f"Merge {len(self.positions)} subtitles"


class RebalanceTextCommand(Command):
    """Rebalance selected cues as one undoable action."""

    def __init__(
        self,
        document: SubtitleDocument,
        positions,
        max_line_length: int = 42,
        max_lines: int = 2,
    ):
        self.document = document
        self._max_line_length = max_line_length
        self._max_lines = max_lines
        self.positions = sorted(set(positions))
        if not self.positions or any(not 0 <= position < len(document.entries)
                                     for position in self.positions):
            raise ValueError("Select subtitles to rebalance.")
        changes: dict[int, tuple[str, str]] = {}
        for position in self.positions:
            old_text = document.entries[position].text
            new_text = rebalance_text(
                old_text, document.format, max_line_length, max_lines
            )
            if new_text != old_text:
                changes[position] = (old_text, new_text)
        self._changes = changes

    @property
    def changed(self) -> bool:
        return bool(self._changes)

    def resulting_text(self, position: int) -> str:
        """Return the post-execution text for ``position`` without mutating."""
        change = self._changes.get(position)
        if change is not None:
            return change[1]
        return self.document.entries[position].text

    def execute(self):
        if self._changes:
            for position, (_old_text, new_text) in self._changes.items():
                self.document.entries[position].text = new_text
            self.document.modified = True

    def undo(self):
        if self._changes:
            for position, (old_text, _new_text) in self._changes.items():
                self.document.entries[position].text = old_text
            self.document.modified = True

    def description(self) -> str:
        return f"Rebalance text in {len(self.positions)} subtitle(s)"
