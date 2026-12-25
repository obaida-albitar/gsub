"""
Concrete command implementations for subtitle editing operations.
"""

from typing import Callable, List, Optional, Union
from gsub.commands.command import Command
from gsub.models import SubtitleEntry, SubtitleDocument, SubtitleFormat, TimeCode
from gsub.text_operations import (
    fix_rtl_punctuation,
    strip_bidi_controls,
    strip_formatting_tags,
    strip_sdh_annotations,
    transform_case,
    wrap_ltr,
    wrap_rtl,
)
from gsub.timing_operations import scale_times, step_ms_for_format


# Timing used when building a new entry from its future neighbors.
NEW_ENTRY_DURATION_MS = 2000
NEW_ENTRY_MIN_DURATION_MS = 200
NEW_ENTRY_GAP_MS = 100
NEW_ENTRY_END_OFFSET_MS = 1000


def build_new_entry(document: SubtitleDocument, position: int) -> SubtitleEntry:
    """Create a new entry to insert at ``position`` with timing derived from
    the entries that will surround it.

    At the end of the document the new entry starts one second after the last
    entry (the historical behaviour). Between two entries it fills the gap:
    100ms after the previous entry, defaulting to a 2s duration but never
    running closer than 100ms to the next entry; a too-small gap falls back to
    a 200ms duration.
    """
    entries = document.entries
    n = len(entries)
    if position < 0 or position >= n:
        position = n

    if position >= n:
        start_ms = (entries[-1].end_time.total_milliseconds + NEW_ENTRY_END_OFFSET_MS
                    if entries else 0)
        end_ms = start_ms + NEW_ENTRY_DURATION_MS
    else:
        next_start_ms = entries[position].start_time.total_milliseconds
        prev_end_ms = (entries[position - 1].end_time.total_milliseconds + NEW_ENTRY_GAP_MS
                       if position > 0 else 0)
        start_ms = prev_end_ms
        end_ms = min(start_ms + NEW_ENTRY_DURATION_MS, next_start_ms - NEW_ENTRY_GAP_MS)
        if end_ms < start_ms + NEW_ENTRY_MIN_DURATION_MS:
            # Even a minimum-length entry doesn't fit before the next
            # subtitle; accept the small overlap rather than a flash-length
            # entry the user can't see or click.
            end_ms = start_ms + NEW_ENTRY_MIN_DURATION_MS

    return SubtitleEntry(
        index=position + 1,  # AddEntryCommand.reindex() fixes this up
        start_time=TimeCode.from_milliseconds(start_ms),
        end_time=TimeCode.from_milliseconds(end_ms),
        text="New subtitle",
    )


class AddEntryCommand(Command):
    """Command to add a new subtitle entry."""
    
    def __init__(self, document: SubtitleDocument, entry: SubtitleEntry, position: int = -1):
        """
        Initialize the add entry command.
        
        Args:
            document: The subtitle document
            entry: The entry to add
            position: Position to insert (-1 for end)
        """
        self.document = document
        self.entry = entry
        self.position = position if position >= 0 else len(document.entries)
    
    def execute(self):
        """Add the entry to the document."""
        if self.position >= len(self.document.entries):
            self.document.entries.append(self.entry)
        else:
            self.document.entries.insert(self.position, self.entry)
        self.document.reindex()
        self.document.modified = True
    
    def undo(self):
        """Remove the added entry."""
        if self.position < len(self.document.entries):
            self.document.entries.pop(self.position)
            self.document.reindex()
            self.document.modified = True
    
    def description(self) -> str:
        return f"Add subtitle at {self.entry.start_time}"


class RemoveEntryCommand(Command):
    """Command to remove a subtitle entry."""
    
    def __init__(self, document: SubtitleDocument, position: int):
        """
        Initialize the remove entry command.
        
        Args:
            document: The subtitle document
            position: Index of the entry to remove
        """
        self.document = document
        self.position = position
        self.removed_entry = None
    
    def execute(self):
        """Remove the entry from the document."""
        if 0 <= self.position < len(self.document.entries):
            self.removed_entry = self.document.entries.pop(self.position)
            self.document.reindex()
            self.document.modified = True
    
    def undo(self):
        """Restore the removed entry."""
        if self.removed_entry:
            self.document.entries.insert(self.position, self.removed_entry)
            self.document.reindex()
            self.document.modified = True
    
    def description(self) -> str:
        return f"Remove subtitle #{self.position + 1}"


class EditTextCommand(Command):
    """Command to edit subtitle text."""
    
    def __init__(self, document: SubtitleDocument, position: int, new_text: str):
        """
        Initialize the edit text command.
        
        Args:
            document: The subtitle document
            position: Index of the entry to edit
            new_text: New text content
        """
        self.document = document
        self.position = position
        self.new_text = new_text
        self.old_text = None
    
    def execute(self):
        """Change the subtitle text."""
        if 0 <= self.position < len(self.document.entries):
            entry = self.document.entries[self.position]
            self.old_text = entry.text
            entry.text = self.new_text
            self.document.modified = True
    
    def undo(self):
        """Restore the original text."""
        if self.old_text is not None and 0 <= self.position < len(self.document.entries):
            self.document.entries[self.position].text = self.old_text
            self.document.modified = True
    
    def description(self) -> str:
        return f"Edit text of subtitle #{self.position + 1}"

    def can_merge(self, other: Command) -> bool:
        return (
            isinstance(other, EditTextCommand)
            and other.document is self.document
            and other.position == self.position
        )

    def merge(self, other: Command) -> None:
        if not isinstance(other, EditTextCommand):
            raise TypeError("Can only merge with another EditTextCommand")
        self.new_text = other.new_text
        if 0 <= self.position < len(self.document.entries):
            self.document.entries[self.position].text = self.new_text
            self.document.modified = True


class EditTimingCommand(Command):
    """Command to edit subtitle timing."""
    
    def __init__(self, document: SubtitleDocument, position: int, 
                 new_start: TimeCode = None, new_end: TimeCode = None):
        """
        Initialize the edit timing command.
        
        Args:
            document: The subtitle document
            position: Index of the entry to edit
            new_start: New start time (None to keep current)
            new_end: New end time (None to keep current)
        """
        self.document = document
        self.position = position
        self.new_start = new_start
        self.new_end = new_end
        self.old_start = None
        self.old_end = None
    
    def execute(self):
        """Change the subtitle timing."""
        if 0 <= self.position < len(self.document.entries):
            entry = self.document.entries[self.position]
            self.old_start = entry.start_time
            self.old_end = entry.end_time
            
            if self.new_start:
                entry.start_time = self.new_start
            if self.new_end:
                entry.end_time = self.new_end
            
            self.document.modified = True
    
    def undo(self):
        """Restore the original timing."""
        if self.old_start is not None and 0 <= self.position < len(self.document.entries):
            entry = self.document.entries[self.position]
            entry.start_time = self.old_start
            entry.end_time = self.old_end
            self.document.modified = True
    
    def description(self) -> str:
        return f"Edit timing of subtitle #{self.position + 1}"


class DuplicateEntryCommand(Command):
    """Command to duplicate a subtitle entry."""
    
    def __init__(self, document: SubtitleDocument, position: int):
        """
        Initialize the duplicate entry command.
        
        Args:
            document: The subtitle document
            position: Index of the entry to duplicate
        """
        self.document = document
        self.position = position
        self.new_position = position + 1
    
    def execute(self):
        """Duplicate the entry."""
        if 0 <= self.position < len(self.document.entries):
            original = self.document.entries[self.position]
            
            # Create a copy with adjusted timing
            duration = max(0, original.duration_ms)
            new_start_ms = max(0, original.end_time.total_milliseconds + 100)  # 100ms gap
            new_end_ms = new_start_ms + duration
            
            duplicate = SubtitleEntry(
                index=original.index + 1,
                start_time=TimeCode.from_milliseconds(new_start_ms),
                end_time=TimeCode.from_milliseconds(new_end_ms),
                text=original.text,
                style=original.style,
                margin_l=original.margin_l,
                margin_r=original.margin_r,
                margin_v=original.margin_v,
                layer=original.layer,
                actor=original.actor,
                effect=original.effect,
                is_comment=original.is_comment,
                cue_settings=original.cue_settings,
                identifier=original.identifier,
            )
            
            self.document.entries.insert(self.new_position, duplicate)
            self.document.reindex()
            self.document.modified = True
    
    def undo(self):
        """Remove the duplicated entry."""
        if self.new_position < len(self.document.entries):
            self.document.entries.pop(self.new_position)
            self.document.reindex()
            self.document.modified = True
    
    def description(self) -> str:
        return f"Duplicate subtitle #{self.position + 1}"


class MoveEntryCommand(Command):
    """Command to move a subtitle entry to a different position."""
    
    def __init__(self, document: SubtitleDocument, from_position: int, to_position: int):
        """
        Initialize the move entry command.
        
        Args:
            document: The subtitle document
            from_position: Current index
            to_position: Target index
        """
        self.document = document
        self.from_position = from_position
        self.to_position = to_position
    
    def execute(self):
        """Move the entry."""
        if (0 <= self.from_position < len(self.document.entries) and
            0 <= self.to_position < len(self.document.entries)):
            entry = self.document.entries.pop(self.from_position)
            self.document.entries.insert(self.to_position, entry)
            self.document.reindex()
            self.document.modified = True
    
    def undo(self):
        """Move the entry back."""
        if (0 <= self.to_position < len(self.document.entries) and
            0 <= self.from_position < len(self.document.entries)):
            entry = self.document.entries.pop(self.to_position)
            self.document.entries.insert(self.from_position, entry)
            self.document.reindex()
            self.document.modified = True
    
    def description(self) -> str:
        return f"Move subtitle from #{self.from_position + 1} to #{self.to_position + 1}"


class TimeShiftCommand(Command):
    """Command to shift timing of multiple subtitles."""
    
    def __init__(
        self,
        document: SubtitleDocument,
        offset_ms: int,
        positions: Optional[List[int]] = None,
        target: str = "both",
    ):
        """
        Initialize the time shift command.
        
        Args:
            document: The subtitle document
            offset_ms: Time offset in milliseconds (can be negative)
            positions: List of entry indices to shift (None for all; [] shifts 0 entries)
            target: Which endpoints to shift ("both", "start", or "end")
        """
        if target not in ("both", "start", "end"):
            raise ValueError(f"Invalid time shift target: {target!r}")
        self.document = document
        self.offset_ms = offset_ms
        self.target = target
        self.positions = (
            list(range(len(document.entries)))
            if positions is None
            else list(positions)
        )
        self._original_times = {
            position: (document.entries[position].start_time.total_milliseconds,
                       document.entries[position].end_time.total_milliseconds)
            for position in self.positions if 0 <= position < len(document.entries)
        }
    
    def execute(self):
        """Shift the timing of selected entries."""
        if not self._original_times:
            return
        min_dur = (
            10
            if self.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
            else 1
        )
        for position, (start, end) in self._original_times.items():
            if 0 <= position < len(self.document.entries):
                entry = self.document.entries[position]
                if self.target == "both":
                    new_start = max(0, start + self.offset_ms)
                    new_end = max(0, end + self.offset_ms)
                elif self.target == "start":
                    new_start = max(0, start + self.offset_ms)
                    new_end = max(end, new_start + min_dur)
                else:  # "end"
                    new_start = start
                    new_end = max(start + min_dur, end + self.offset_ms)
                entry.start_time = TimeCode.from_milliseconds(new_start)
                entry.end_time = TimeCode.from_milliseconds(new_end)
        self.document.modified = True
    
    def undo(self):
        """Restore exact timings, including values clamped to zero on execute."""
        if not self._original_times:
            return
        for position, (start, end) in self._original_times.items():
            if 0 <= position < len(self.document.entries):
                entry = self.document.entries[position]
                entry.start_time = TimeCode.from_milliseconds(start)
                entry.end_time = TimeCode.from_milliseconds(end)
        self.document.modified = True
    
    def description(self) -> str:
        count = len(self._original_times)
        direction = "forward" if self.offset_ms > 0 else "backward"
        return f"Shift {count} subtitle(s) {direction} by {abs(self.offset_ms)}ms"


class EditMarginsCommand(Command):
    """Command to edit subtitle margins (ASS/SSA position overrides)."""

    def __init__(self, document: SubtitleDocument, position: int,
                 new_margin_l: int, new_margin_r: int, new_margin_v: int):
        self.document = document
        self.position = position
        self.new_margin_l = new_margin_l
        self.new_margin_r = new_margin_r
        self.new_margin_v = new_margin_v
        self.old_margin_l = None
        self.old_margin_r = None
        self.old_margin_v = None

    def execute(self):
        if 0 <= self.position < len(self.document.entries):
            entry = self.document.entries[self.position]
            self.old_margin_l = entry.margin_l
            self.old_margin_r = entry.margin_r
            self.old_margin_v = entry.margin_v
            entry.margin_l = self.new_margin_l
            entry.margin_r = self.new_margin_r
            entry.margin_v = self.new_margin_v
            self.document.modified = True

    def undo(self):
        if self.old_margin_l is not None and 0 <= self.position < len(self.document.entries):
            entry = self.document.entries[self.position]
            entry.margin_l = self.old_margin_l
            entry.margin_r = self.old_margin_r
            entry.margin_v = self.old_margin_v
            self.document.modified = True

    def description(self) -> str:
        return f"Edit margins of subtitle #{self.position + 1}"


class SortByTimeCommand(Command):
    """Command to sort subtitles by start time."""

    def __init__(self, document: SubtitleDocument):
        self.document = document
        self.old_order = []

    def execute(self):
        self.old_order = list(self.document.entries)
        self.document.sort_by_time()

    def undo(self):
        self.document.entries.clear()
        self.document.entries.extend(self.old_order)
        self.document.reindex()
        self.document.modified = True

    def description(self) -> str:
        return "Sort subtitles by time"


class EditEntryMetadataCommand(Command):
    """Command to edit ASS entry metadata (layer, actor, effect)."""

    def __init__(
        self,
        document: SubtitleDocument,
        position: int,
        layer: Optional[int] = None,
        actor: Optional[str] = None,
        effect: Optional[str] = None,
    ):
        self.document = document
        self.position = position
        self.new_layer = layer
        self.new_actor = actor
        self.new_effect = effect
        self._old_layer: Optional[int] = None
        self._old_actor: Optional[str] = None
        self._old_effect: Optional[str] = None
        self._captured = False

    def execute(self):
        if 0 <= self.position < len(self.document.entries):
            entry = self.document.entries[self.position]
            self._old_layer = entry.layer
            self._old_actor = entry.actor
            self._old_effect = entry.effect
            self._captured = True
            if self.new_layer is not None:
                entry.layer = int(self.new_layer)
            if self.new_actor is not None:
                entry.actor = self.new_actor
            if self.new_effect is not None:
                entry.effect = self.new_effect
            self.document.modified = True

    def undo(self):
        if self._captured and 0 <= self.position < len(self.document.entries):
            entry = self.document.entries[self.position]
            entry.layer = self._old_layer
            entry.actor = self._old_actor
            entry.effect = self._old_effect
            self.document.modified = True

    def description(self) -> str:
        return f"Edit metadata of subtitle #{self.position + 1}"


class BatchTimingFixCommand(Command):
    """Snapshot-based undoable timing update across multiple cues."""

    def __init__(
        self,
        document: SubtitleDocument,
        new_times: List[tuple[int, int]],
        fix_description: str = "Fix subtitle timing",
    ):
        self.document = document
        self._description = fix_description
        self._changes: dict[int, tuple[tuple[int, int], tuple[int, int]]] = {}
        for pos, (entry, (new_s, new_e)) in enumerate(zip(document.entries, new_times)):
            old_s = entry.start_time.total_milliseconds
            old_e = entry.end_time.total_milliseconds
            if (new_s, new_e) != (old_s, old_e):
                self._changes[pos] = ((old_s, old_e), (new_s, new_e))

    @property
    def changed(self) -> bool:
        return bool(self._changes)

    def execute(self):
        if not self._changes:
            return
        for pos, (_old_pair, (new_s, new_e)) in self._changes.items():
            if 0 <= pos < len(self.document.entries):
                entry = self.document.entries[pos]
                entry.start_time = TimeCode.from_milliseconds(new_s)
                entry.end_time = TimeCode.from_milliseconds(new_e)
        self.document.modified = True

    def undo(self):
        if not self._changes:
            return
        for pos, ((old_s, old_e), _new_pair) in self._changes.items():
            if 0 <= pos < len(self.document.entries):
                entry = self.document.entries[pos]
                entry.start_time = TimeCode.from_milliseconds(old_s)
                entry.end_time = TimeCode.from_milliseconds(old_e)
        self.document.modified = True

    def description(self) -> str:
        return self._description


class ScaleTimingCommand(BatchTimingFixCommand):
    """Scale cue timings linearly around ``pivot_ms`` (e.g. FPS conversion)."""

    def __init__(
        self,
        document: SubtitleDocument,
        factor: float,
        pivot_ms: int = 0,
        positions: Optional[List[int]] = None,
    ):
        self.factor = factor
        self.pivot_ms = pivot_ms
        step_ms = step_ms_for_format(document.format)
        new_times = scale_times(
            document.entries,
            factor,
            pivot_ms=pivot_ms,
            step_ms=step_ms,
            positions=positions,
        )
        super().__init__(document, new_times, f"Scale timing ({factor:.4g}x)")


class TransformTextCommand(Command):
    """Apply a formatting-aware text transformation to selected cues."""

    _MODE_LABELS = {
        "upper": "Convert to UPPERCASE",
        "lower": "Convert to lowercase",
        "title": "Convert to Title Case",
        "sentence": "Convert to Sentence case",
        "strip_tags": "Strip formatting tags",
        "strip_sdh": "Strip SDH annotations",
        "fix_rtl_punctuation": "Fix RTL punctuation",
        "wrap_rtl": "Wrap as RTL",
        "wrap_ltr": "Wrap as LTR",
        "strip_bidi": "Strip BiDi controls",
    }

    def __init__(
        self,
        document: SubtitleDocument,
        positions: Optional[List[int]],
        transform: Union[str, Callable[[str, SubtitleFormat], str]],
        fix_description: Optional[str] = None,
    ):
        self.document = document
        if isinstance(transform, str):
            mode = transform
            if mode in ("upper", "lower", "title", "sentence"):
                fn = lambda text, fmt, _m=mode: transform_case(text, fmt, _m)  # noqa: E731
            elif mode == "strip_tags":
                fn = strip_formatting_tags
            elif mode == "strip_sdh":
                fn = strip_sdh_annotations
            elif mode == "fix_rtl_punctuation":
                fn = fix_rtl_punctuation
            elif mode == "wrap_rtl":
                fn = wrap_rtl
            elif mode == "wrap_ltr":
                fn = wrap_ltr
            elif mode == "strip_bidi":
                fn = strip_bidi_controls
            else:
                raise ValueError(f"Unsupported text transform: {mode!r}")
            default_desc = self._MODE_LABELS.get(mode, "Transform subtitle text")
        elif callable(transform):
            fn = transform
            default_desc = "Transform subtitle text"
        else:
            raise TypeError("transform must be a mode string or callable")

        self._description = fix_description or default_desc
        target_positions = (
            list(range(len(document.entries)))
            if positions is None
            else sorted(set(positions))
        )
        self._changes: dict[int, tuple[str, str]] = {}
        for pos in target_positions:
            if 0 <= pos < len(document.entries):
                old_text = document.entries[pos].text
                new_text = fn(old_text, document.format)
                if new_text != old_text:
                    self._changes[pos] = (old_text, new_text)

    @property
    def changed(self) -> bool:
        return bool(self._changes)

    def execute(self):
        if not self._changes:
            return
        for pos, (_old_text, new_text) in self._changes.items():
            if 0 <= pos < len(self.document.entries):
                self.document.entries[pos].text = new_text
        self.document.modified = True

    def undo(self):
        if not self._changes:
            return
        for pos, (old_text, _new_text) in self._changes.items():
            if 0 <= pos < len(self.document.entries):
                self.document.entries[pos].text = old_text
        self.document.modified = True

    def description(self) -> str:
        return self._description


class MoveEntriesCommand(Command):
    """Move one or more selected subtitle entries up (-1) or down (+1) by 1 row."""

    def __init__(
        self,
        document: SubtitleDocument,
        positions: List[int],
        direction: int,
    ):
        if direction not in (-1, 1):
            raise ValueError("direction must be -1 (up) or 1 (down)")
        self.document = document
        self.direction = direction
        n = len(document.entries)
        valid = sorted({p for p in positions if 0 <= p < n})
        self.positions = valid
        self.new_positions: List[int] = list(valid)
        self._old_order = list(document.entries)
        self._new_order = list(document.entries)
        self._changed = False

        if not valid:
            return
        if direction == -1 and valid[0] > 0:
            order = list(document.entries)
            for pos in valid:
                order[pos - 1], order[pos] = order[pos], order[pos - 1]
            self._new_order = order
            self.new_positions = [p - 1 for p in valid]
            self._changed = True
        elif direction == 1 and valid[-1] < n - 1:
            order = list(document.entries)
            for pos in reversed(valid):
                order[pos + 1], order[pos] = order[pos], order[pos + 1]
            self._new_order = order
            self.new_positions = [p + 1 for p in valid]
            self._changed = True

    @property
    def changed(self) -> bool:
        return self._changed

    def execute(self):
        if not self._changed:
            return
        self.document.entries[:] = self._new_order
        self.document.reindex()
        self.document.modified = True

    def undo(self):
        if not self._changed:
            return
        self.document.entries[:] = self._old_order
        self.document.reindex()
        self.document.modified = True

    def description(self) -> str:
        arrow = "up" if self.direction < 0 else "down"
        return f"Move {len(self.positions)} subtitle(s) {arrow}"
