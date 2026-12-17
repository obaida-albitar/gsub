"""GTK-free state for a continuous, document-local proofreading session.

Review tokens are private runtime attributes: deepcopy-based undo commands carry
them forward, while subtitle parsers/serializers never write them to the file.
An ignored warning also includes the cue's content, so editing that cue brings
the warning back instead of hiding a newly introduced problem.
"""

from dataclasses import dataclass
from itertools import count
import math

from gsub.commands.subtitle_commands import EditTimingCommand, RemoveEntryCommand
from gsub.commands.text_commands import RebalanceTextCommand
from gsub.models import SubtitleFormat, TimeCode
from gsub.quality import QualityIssue, QualitySettings, check_quality, text_metrics
from gsub.text_operations import rebalance_text
from gsub.timing_operations import quantize_ms, step_ms_for_format


_TOKEN_ATTR = "_gsub_quality_review_token"
_TOKEN_COUNTER = count(1)
REBALANCE_CODES = frozenset(("text.line_length", "text.line_count"))
FIXABLE_CODES = frozenset((
    "text.line_length",
    "text.line_count",
    "timing.overlap",
    "timing.small_gap",
    "timing.too_short",
    "timing.too_long",
    "timing.invalid_duration",
    "text.reading_speed",
    "text.empty",
))
_LIMIT_NAMES = {
    "text.reading_speed": "max_cps",
    "text.line_length": "max_chars_per_line",
    "text.line_count": "max_lines",
    "timing.too_short": "min_duration_ms",
    "timing.too_long": "max_duration_ms",
    "timing.small_gap": "min_gap_ms",
}


def _fingerprint(entry):
    return (entry.text, entry.start_time.total_milliseconds,
            entry.end_time.total_milliseconds, entry.style, entry.layer,
            entry.actor, entry.effect, entry.margin_l, entry.margin_r,
            entry.margin_v)


@dataclass(frozen=True)
class RebalancePreview:
    document_id: int
    entry_token: str
    fingerprint: tuple
    before: str
    after: str
    max_line_length: int
    max_lines: int = 2


@dataclass(frozen=True)
class QualityFixPreview:
    document_id: int
    entry_token: str
    fingerprint: tuple
    issue_code: str
    before: str
    after: str
    description: str
    settings_snapshot: tuple
    related_token: str | None = None
    related_fingerprint: tuple | None = None
    action_signature: tuple | None = None


class QualityReview:
    """Filter, navigate and ignore issues without changing the subtitle file."""

    def __init__(self, document, settings=None):
        self.document = document
        self.settings = settings or QualitySettings()
        self.filter_code = None
        self.all_issues = []
        self.issues = []
        self.current_index = -1
        self._dismissed = set()
        self._known_entries = {}
        self._current_key = None
        self._ignored_count = 0
        self._issue_key_cache = {}
        self._issue_keys = None
        self.refresh()

    def _assign_tokens(self):
        known = {}
        duplicates = None
        old_known = self._known_entries
        for entry in self.document.entries:
            token = getattr(entry, _TOKEN_ATTR, None)
            if not isinstance(token, str):
                token = f"q{next(_TOKEN_COUNTER)}"
                setattr(entry, _TOKEN_ATTR, token)
                known[token] = entry
            elif token not in known:
                known[token] = entry
            else:
                if duplicates is None:
                    duplicates = {}
                group = duplicates.get(token)
                if group is None:
                    duplicates[token] = [known[token], entry]
                else:
                    group.append(entry)
        if duplicates is not None:
            for token, entries in duplicates.items():
                # Duplicating a cue deepcopies its token too. Prefer the original
                # live object when available, then give each new copy its own ID.
                old = old_known.get(token)
                keeper = next((entry for entry in entries if entry is old), entries[0])
                known[token] = keeper
                for entry in entries:
                    if entry is keeper:
                        continue
                    new_token = f"q{next(_TOKEN_COUNTER)}"
                    setattr(entry, _TOKEN_ATTR, new_token)
                    known[new_token] = entry
        self._known_entries = known

    def issue_key(self, issue):
        entry = self.document.entries[issue.position]
        related = None
        if issue.related_position is not None:
            neighbor = self.document.entries[issue.related_position]
            related = (getattr(neighbor, _TOKEN_ATTR), _fingerprint(neighbor))
        limit_name = _LIMIT_NAMES.get(issue.code)
        limit = getattr(self.settings, limit_name) if limit_name else None
        # Messages can contain cue numbers. Those change after unrelated
        # insertions, so the stable key describes the actual state instead.
        return (getattr(entry, _TOKEN_ATTR), issue.code, _fingerprint(entry),
                related, limit, issue.severity)

    def key_at(self, index: int):
        """Return the cached stable key for ``self.issues[index]``."""
        key = self._issue_key_cache.get(index)
        if key is None:
            key = self.issue_key(self.issues[index])
            self._issue_key_cache[index] = key
        return key

    @property
    def issue_keys(self):
        """Cached stable keys corresponding to ``self.issues``."""
        if self._issue_keys is None:
            self._issue_keys = [self.key_at(index) for index in range(len(self.issues))]
        return self._issue_keys

    @property
    def current_issue(self) -> QualityIssue | None:
        if 0 <= self.current_index < len(self.issues):
            return self.issues[self.current_index]
        return None

    @property
    def ignored_count(self):
        return self._ignored_count

    def _find_index_for_key(self, key) -> int | None:
        if key is None or not self.issues:
            return None
        target_token, target_code = key[0], key[1]
        entries = self.document.entries
        for index, issue in enumerate(self.issues):
            if issue.code != target_code:
                continue
            if getattr(entries[issue.position], _TOKEN_ATTR, None) != target_token:
                continue
            if self.key_at(index) == key:
                return index
        return None

    def refresh(self):
        previous_index = self.current_index
        self._assign_tokens()
        self.all_issues = check_quality(self.document, self.settings)
        self._issue_key_cache = {}
        self._issue_keys = None
        filter_code = self.filter_code
        if not self._dismissed:
            self._ignored_count = 0
            if filter_code is None:
                self.issues = list(self.all_issues)
            else:
                self.issues = [issue for issue in self.all_issues
                               if issue.code == filter_code]
        else:
            dismissed = self._dismissed
            dismissed_pairs = {(key[0], key[1]) for key in dismissed}
            entries = self.document.entries
            key_cache = self._issue_key_cache
            ignored = 0
            filtered = []
            for issue in self.all_issues:
                pair = (getattr(entries[issue.position], _TOKEN_ATTR), issue.code)
                if pair in dismissed_pairs:
                    key = self.issue_key(issue)
                    if key in dismissed:
                        ignored += 1
                        continue
                    if filter_code is None or issue.code == filter_code:
                        key_cache[len(filtered)] = key
                        filtered.append(issue)
                elif filter_code is None or issue.code == filter_code:
                    filtered.append(issue)
            self._ignored_count = ignored
            self.issues = filtered

        found = self._find_index_for_key(self._current_key)
        if found is not None:
            self.current_index = found
        else:
            self.current_index = min(max(0, previous_index), len(self.issues) - 1)
        self._remember_current()

    def _remember_current(self):
        if 0 <= self.current_index < len(self.issues):
            self._current_key = self.key_at(self.current_index)
        else:
            self._current_key = None

    def set_filter(self, code):
        self.filter_code = code
        self.refresh()

    def select_key(self, key):
        index = self._find_index_for_key(key)
        if index is not None:
            self.current_index = index
            self._remember_current()
            return self.issues[index]
        return None

    def move(self, offset):
        if self.issues:
            self.current_index = (self.current_index + offset) % len(self.issues)
            self._remember_current()
        return self.current_issue

    def dismiss_current(self):
        if 0 <= self.current_index < len(self.issues):
            self._dismissed.add(self.key_at(self.current_index))
            self.refresh()

    def reset_ignored(self):
        self._dismissed.clear()
        self.refresh()

    def preview_rebalance(self):
        issue = self.current_issue
        if issue is None or issue.code not in REBALANCE_CODES:
            raise ValueError("Select a line-length or line-count issue to rebalance.")
        entry = self.document.entries[issue.position]
        after = rebalance_text(
            entry.text,
            self.document.format,
            self.settings.max_chars_per_line,
            self.settings.max_lines,
        )
        if after == entry.text:
            raise ValueError("This subtitle is already balanced; edit or split it manually.")
        return RebalancePreview(
            id(self.document),
            getattr(entry, _TOKEN_ATTR),
            _fingerprint(entry),
            entry.text,
            after,
            self.settings.max_chars_per_line,
            self.settings.max_lines,
        )

    def command_for_preview(self, preview):
        """Validate the preview and build a fresh command, keeping newer edits.

        Constructing the command only now, rather than storing one at preview
        time, preserves edits made to other cues while the preview was open.
        """
        if preview.document_id != id(self.document):
            raise ValueError("The document changed. Preview the fix again.")
        matches = [(position, entry) for position, entry in enumerate(self.document.entries)
                   if getattr(entry, _TOKEN_ATTR, None) == preview.entry_token]
        if len(matches) != 1 or _fingerprint(matches[0][1]) != preview.fingerprint:
            raise ValueError("The subtitle changed. Preview the fix again.")
        if (preview.max_line_length != self.settings.max_chars_per_line
                or preview.max_lines != self.settings.max_lines):
            raise ValueError("The quality limits changed. Preview the fix again.")
        position = matches[0][0]
        command = RebalanceTextCommand(
            self.document,
            [position],
            preview.max_line_length,
            preview.max_lines,
        )
        if command.resulting_text(position) != preview.after:
            raise ValueError("The subtitle changed. Preview the fix again.")
        return command

    def _settings_snapshot(self) -> tuple:
        s = self.settings
        return (
            s.max_cps,
            s.max_chars_per_line,
            s.max_lines,
            s.min_duration_ms,
            s.max_duration_ms,
            s.min_gap_ms,
            s.check_overlaps,
        )

    def _next_neighbor_start(self, position: int) -> int | None:
        """Return the earliest start time of a following cue in the same group."""
        entries = self.document.entries
        target = entries[position]
        target_start = target.start_time.total_milliseconds
        target_end = target.end_time.total_milliseconds
        is_ass = self.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        target_group = ((target.style or "Default"), target.layer) if is_ass else None
        candidates = []
        for idx, entry in enumerate(entries):
            if idx == position or getattr(entry, "is_comment", False):
                continue
            if is_ass and ((entry.style or "Default"), entry.layer) != target_group:
                continue
            if entry.duration_ms <= 0:
                continue
            s_ms = entry.start_time.total_milliseconds
            if (s_ms, entry.end_time.total_milliseconds, idx) > (target_start, target_end, position):
                candidates.append(s_ms)
        return min(candidates) if candidates else None

    @staticmethod
    def _ceil_step(ms: int, step_ms: int) -> int:
        if ms <= 0:
            return 0
        if step_ms <= 1:
            return int(ms)
        return ((int(ms) + step_ms - 1) // step_ms) * step_ms

    @staticmethod
    def _floor_step(ms: int, step_ms: int) -> int:
        if ms <= 0:
            return 0
        if step_ms <= 1:
            return int(ms)
        return (int(ms) // step_ms) * step_ms

    def _compute_fix(self, position: int, code: str, related_pos: int | None):
        """Return ``(before_str, after_str, description, command, action_signature)``."""
        entries = self.document.entries
        entry = entries[position]
        fmt = self.document.format
        step_ms = step_ms_for_format(fmt)
        q_gap = self._ceil_step(self.settings.min_gap_ms, step_ms)
        cur_s = entry.start_time.total_milliseconds
        cur_e = entry.end_time.total_milliseconds

        def fmt_span(idx: int, s_ms: int, e_ms: int) -> str:
            return (
                f"Subtitle #{idx + 1}: "
                f"{TimeCode.from_milliseconds(s_ms)} -> {TimeCode.from_milliseconds(e_ms)}"
            )

        if code in REBALANCE_CODES:
            after = rebalance_text(
                entry.text,
                fmt,
                self.settings.max_chars_per_line,
                self.settings.max_lines,
            )
            if after == entry.text:
                raise ValueError("This subtitle is already balanced; edit or split it manually.")
            cmd = RebalanceTextCommand(
                self.document,
                [position],
                self.settings.max_chars_per_line,
                self.settings.max_lines,
            )
            return entry.text, after, "Rebalance text", cmd, ("rebalance", after)

        if code == "text.empty":
            return (
                entry.text or "(empty)",
                "(Remove empty subtitle)",
                "Remove Empty Subtitle",
                RemoveEntryCommand(self.document, position),
                ("remove",),
            )

        if code == "timing.invalid_duration":
            dur = max(step_ms, self.settings.min_duration_ms)
            new_e = max(cur_s + step_ms, quantize_ms(cur_s + dur, step_ms))
            cmd = EditTimingCommand(
                self.document,
                position,
                new_end=TimeCode.from_milliseconds(new_e),
            )
            return (
                fmt_span(position, cur_s, cur_e),
                fmt_span(position, cur_s, new_e),
                "Fix invalid duration",
                cmd,
                ("timing", "entry", cur_s, new_e),
            )

        if code == "timing.too_long":
            new_e = max(cur_s + step_ms, self._floor_step(cur_s + self.settings.max_duration_ms, step_ms))
            if new_e >= cur_e:
                raise ValueError("Subtitle duration is already within the maximum limit.")
            cmd = EditTimingCommand(
                self.document,
                position,
                new_end=TimeCode.from_milliseconds(new_e),
            )
            return (
                fmt_span(position, cur_s, cur_e),
                fmt_span(position, cur_s, new_e),
                "Cap maximum duration",
                cmd,
                ("timing", "entry", cur_s, new_e),
            )

        if code == "timing.too_short":
            target_e = quantize_ms(cur_s + self.settings.min_duration_ms, step_ms)
            if target_e < cur_s + self.settings.min_duration_ms and step_ms > 1:
                target_e = self._ceil_step(cur_s + self.settings.min_duration_ms, step_ms)
            next_s = self._next_neighbor_start(position)
            if next_s is not None:
                limit_e = self._floor_step(max(0, next_s - q_gap), step_ms)
                if limit_e <= cur_e:
                    limit_e = self._floor_step(next_s, step_ms)
                new_e = min(target_e, limit_e)
            else:
                new_e = target_e
            if new_e <= cur_e:
                raise ValueError("Not enough space before the next subtitle to extend duration.")
            cmd = EditTimingCommand(
                self.document,
                position,
                new_end=TimeCode.from_milliseconds(new_e),
            )
            return (
                fmt_span(position, cur_s, cur_e),
                fmt_span(position, cur_s, new_e),
                "Extend duration",
                cmd,
                ("timing", "entry", cur_s, new_e),
            )

        if code == "text.reading_speed":
            metrics = text_metrics(entry.text, max(1, cur_e - cur_s), fmt)
            chars = metrics.character_count
            if self.settings.max_cps <= 0 or chars == 0:
                raise ValueError("Cannot reduce reading speed automatically.")
            needed_ms = int(math.ceil(chars * 1000.0 / self.settings.max_cps))
            needed_ms = self._ceil_step(needed_ms, step_ms)
            max_e = self._floor_step(cur_s + self.settings.max_duration_ms, step_ms)
            target_e = min(cur_s + needed_ms, max_e)
            next_s = self._next_neighbor_start(position)
            if next_s is not None:
                limit_e = self._floor_step(max(0, next_s - q_gap), step_ms)
                if limit_e <= cur_e:
                    limit_e = self._floor_step(next_s, step_ms)
                target_e = min(target_e, limit_e)
            if target_e <= cur_e:
                raise ValueError("Not enough headroom before limit or next subtitle to reduce reading speed.")
            cmd = EditTimingCommand(
                self.document,
                position,
                new_end=TimeCode.from_milliseconds(target_e),
            )
            return (
                fmt_span(position, cur_s, cur_e),
                fmt_span(position, cur_s, target_e),
                "Extend duration for reading speed",
                cmd,
                ("timing", "entry", cur_s, target_e),
            )

        if code == "timing.overlap":
            if related_pos is None or not 0 <= related_pos < len(entries):
                raise ValueError("Overlapping subtitle reference is missing.")
            prev = entries[related_pos]
            prev_s = prev.start_time.total_milliseconds
            prev_e = prev.end_time.total_milliseconds
            min_dur = max(step_ms, self.settings.min_duration_ms)
            target_prev_e = self._floor_step(max(0, cur_s - q_gap), step_ms)
            if target_prev_e - prev_s >= min_dur:
                cmd = EditTimingCommand(
                    self.document,
                    related_pos,
                    new_end=TimeCode.from_milliseconds(target_prev_e),
                )
                return (
                    fmt_span(related_pos, prev_s, prev_e),
                    fmt_span(related_pos, prev_s, target_prev_e),
                    "Resolve overlap by trimming previous subtitle",
                    cmd,
                    ("timing", "related", prev_s, target_prev_e),
                )
            new_cur_s = self._ceil_step(prev_e + q_gap, step_ms)
            if cur_e - new_cur_s >= min_dur:
                cmd = EditTimingCommand(
                    self.document,
                    position,
                    new_start=TimeCode.from_milliseconds(new_cur_s),
                )
                return (
                    fmt_span(position, cur_s, cur_e),
                    fmt_span(position, new_cur_s, cur_e),
                    "Resolve overlap by adjusting start time",
                    cmd,
                    ("timing", "entry", new_cur_s, cur_e),
                )
            dur = max(min_dur, cur_e - cur_s)
            shifted_end = self._ceil_step(max(cur_e, new_cur_s + dur), step_ms)
            next_s = self._next_neighbor_start(position)
            can_shift_cleanly = next_s is None
            if next_s is not None:
                limit_e = self._floor_step(max(0, next_s - q_gap), step_ms)
                if limit_e - new_cur_s >= min_dur:
                    shifted_end = min(shifted_end, limit_e)
                    can_shift_cleanly = True
            if can_shift_cleanly:
                cmd = EditTimingCommand(
                    self.document,
                    position,
                    new_start=TimeCode.from_milliseconds(new_cur_s),
                    new_end=TimeCode.from_milliseconds(shifted_end),
                )
                return (
                    fmt_span(position, cur_s, cur_e),
                    fmt_span(position, new_cur_s, shifted_end),
                    "Resolve overlap by shifting subtitle start",
                    cmd,
                    ("timing", "entry", new_cur_s, shifted_end),
                )
            if target_prev_e >= prev_s + step_ms:
                cmd = EditTimingCommand(
                    self.document,
                    related_pos,
                    new_end=TimeCode.from_milliseconds(target_prev_e),
                )
                return (
                    fmt_span(related_pos, prev_s, prev_e),
                    fmt_span(related_pos, prev_s, target_prev_e),
                    "Resolve overlap by trimming previous subtitle",
                    cmd,
                    ("timing", "related", prev_s, target_prev_e),
                )
            cmd = EditTimingCommand(
                self.document,
                position,
                new_start=TimeCode.from_milliseconds(new_cur_s),
                new_end=TimeCode.from_milliseconds(shifted_end),
            )
            return (
                fmt_span(position, cur_s, cur_e),
                fmt_span(position, new_cur_s, shifted_end),
                "Resolve overlap by shifting subtitle start",
                cmd,
                ("timing", "entry", new_cur_s, shifted_end),
            )

        if code == "timing.small_gap":
            if related_pos is None or not 0 <= related_pos < len(entries):
                raise ValueError("Preceding subtitle reference is missing.")
            prev = entries[related_pos]
            prev_s = prev.start_time.total_milliseconds
            prev_e = prev.end_time.total_milliseconds
            min_dur = max(step_ms, self.settings.min_duration_ms)
            target_prev_e = self._floor_step(max(0, cur_s - q_gap), step_ms)
            if target_prev_e - prev_s >= min_dur:
                cmd = EditTimingCommand(
                    self.document,
                    related_pos,
                    new_end=TimeCode.from_milliseconds(target_prev_e),
                )
                return (
                    fmt_span(related_pos, prev_s, prev_e),
                    fmt_span(related_pos, prev_s, target_prev_e),
                    "Enforce minimum gap by trimming previous subtitle",
                    cmd,
                    ("timing", "related", prev_s, target_prev_e),
                )
            target_cur_s = self._ceil_step(prev_e + q_gap, step_ms)
            if cur_e - target_cur_s >= min_dur:
                cmd = EditTimingCommand(
                    self.document,
                    position,
                    new_start=TimeCode.from_milliseconds(target_cur_s),
                )
                return (
                    fmt_span(position, cur_s, cur_e),
                    fmt_span(position, target_cur_s, cur_e),
                    "Enforce minimum gap by adjusting start time",
                    cmd,
                    ("timing", "entry", target_cur_s, cur_e),
                )
            if target_prev_e >= prev_s + step_ms:
                cmd = EditTimingCommand(
                    self.document,
                    related_pos,
                    new_end=TimeCode.from_milliseconds(target_prev_e),
                )
                return (
                    fmt_span(related_pos, prev_s, prev_e),
                    fmt_span(related_pos, prev_s, target_prev_e),
                    "Enforce minimum gap by trimming previous subtitle",
                    cmd,
                    ("timing", "related", prev_s, target_prev_e),
                )
            new_cur_e = max(cur_e, target_cur_s + min_dur)
            cmd = EditTimingCommand(
                self.document,
                position,
                new_start=TimeCode.from_milliseconds(target_cur_s),
                new_end=TimeCode.from_milliseconds(new_cur_e),
            )
            return (
                fmt_span(position, cur_s, cur_e),
                fmt_span(position, target_cur_s, new_cur_e),
                "Enforce minimum gap by shifting subtitle",
                cmd,
                ("timing", "entry", target_cur_s, new_cur_e),
            )

        raise ValueError(f"No automatic quick-fix is available for {code!r}.")

    def preview_fix(self) -> QualityFixPreview:
        """Build a preview for the currently selected quality issue (any of the 9 codes)."""
        issue = self.current_issue
        if issue is None or issue.code not in FIXABLE_CODES:
            raise ValueError("Select a quality issue to preview a fix.")
        entry = self.document.entries[issue.position]
        before, after, desc, _cmd, action_sig = self._compute_fix(
            issue.position, issue.code, issue.related_position
        )
        related_token = None
        related_fp = None
        if issue.related_position is not None and 0 <= issue.related_position < len(self.document.entries):
            rel = self.document.entries[issue.related_position]
            related_token = getattr(rel, _TOKEN_ATTR)
            related_fp = _fingerprint(rel)
        return QualityFixPreview(
            document_id=id(self.document),
            entry_token=getattr(entry, _TOKEN_ATTR),
            fingerprint=_fingerprint(entry),
            issue_code=issue.code,
            before=before,
            after=after,
            description=desc,
            settings_snapshot=self._settings_snapshot(),
            related_token=related_token,
            related_fingerprint=related_fp,
            action_signature=action_sig,
        )

    def command_for_fix_preview(self, preview: QualityFixPreview):
        """Validate a :class:`QualityFixPreview` and build a fresh undoable command."""
        if preview.document_id != id(self.document):
            raise ValueError("The document changed. Preview the fix again.")
        if preview.settings_snapshot != self._settings_snapshot():
            raise ValueError("The quality limits changed. Preview the fix again.")
        matches = [
            (position, entry)
            for position, entry in enumerate(self.document.entries)
            if getattr(entry, _TOKEN_ATTR, None) == preview.entry_token
        ]
        if len(matches) != 1 or _fingerprint(matches[0][1]) != preview.fingerprint:
            raise ValueError("The subtitle changed. Preview the fix again.")
        position = matches[0][0]
        related_pos = None
        if preview.related_token is not None:
            rel_matches = [
                (rpos, rentry)
                for rpos, rentry in enumerate(self.document.entries)
                if getattr(rentry, _TOKEN_ATTR, None) == preview.related_token
            ]
            if len(rel_matches) != 1 or _fingerprint(rel_matches[0][1]) != preview.related_fingerprint:
                raise ValueError("The related subtitle changed. Preview the fix again.")
            related_pos = rel_matches[0][0]
        _before, after, _desc, command, action_sig = self._compute_fix(
            position, preview.issue_code, related_pos
        )
        if preview.action_signature is not None:
            if action_sig != preview.action_signature:
                raise ValueError("The subtitle changed. Preview the fix again.")
        elif after != preview.after:
            raise ValueError("The subtitle changed. Preview the fix again.")
        return command
