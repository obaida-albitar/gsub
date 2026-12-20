"""Readability checks shared by the editor and document quality dialog.

These are configurable editorial suggestions, not format errors. They never
change a document. Character counts include spaces and punctuation, exclude
line separators/formatting, and count combining marks with their base letter.
"""

from dataclasses import asdict, dataclass, fields
import html
import math
from operator import attrgetter
import re
import unicodedata

from gsub.models import SubtitleDocument, SubtitleFormat
from gsub.parsers.ass_tags import BLOCK_PATTERN, parse_override_block
from gsub.text_operations import SRT_BREAK_RE, SRT_TAG_RE


@dataclass(frozen=True)
class QualitySettings:
    max_cps: float = 20.0
    max_chars_per_line: int = 42
    max_lines: int = 2
    min_duration_ms: int = 1000
    max_duration_ms: int = 7000
    min_gap_ms: int = 80
    check_overlaps: bool = True

    def __post_init__(self):
        for name in ("max_cps", "max_chars_per_line", "max_lines",
                     "min_duration_ms", "max_duration_ms", "min_gap_ms"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be a number")
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a finite nonnegative number")
            if name != "max_cps" and not isinstance(value, int):
                raise ValueError(f"{name} must be a whole number")
        if self.max_chars_per_line < 1 or self.max_lines < 1:
            raise ValueError("Line limits must be positive")
        if self.max_duration_ms < self.min_duration_ms:
            raise ValueError("Maximum duration must be at least the minimum duration")
        if not isinstance(self.check_overlaps, bool):
            raise ValueError("check_overlaps must be a boolean")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, values: dict | None) -> "QualitySettings":
        """Load user settings; damaged or obsolete configuration uses defaults."""
        if not isinstance(values, dict):
            return cls()
        names = {field.name for field in fields(cls)}
        try:
            return cls(**{k: v for k, v in values.items() if k in names})
        except (TypeError, ValueError):
            return cls()


@dataclass(frozen=True, slots=True)
class TextMetrics:
    visible_text: str
    character_count: int
    line_lengths: tuple[int, ...]
    cps: float | None

    @property
    def line_count(self) -> int:
        return len(self.line_lengths)

    @property
    def longest_line(self) -> int:
        return max(self.line_lengths, default=0)


@dataclass(frozen=True, slots=True)
class QualityIssue:
    position: int
    code: str
    message: str
    severity: str = "warning"
    related_position: int | None = None


_SRT_TAG = SRT_TAG_RE
_SRT_BREAK = SRT_BREAK_RE
# Pre-filter for override blocks that could contain a top-level \p or \r tag
# (excluding \pos and \pbo, which never toggle drawing mode).
_DRAWING_MAYBE_RE = re.compile(r"\\(?:[pP](?!os|bo)|[rR])")
_PAREN_GROUP_RE = re.compile(r"\([^()]*\)")
_TOP_DRAWING_TAG_RE = re.compile(r"\\(?:([pP])(?!os|bo)([^\\]*)|([rR])([a-zA-Z]?))")
_EXCLUDED_CATEGORIES = frozenset(("Cf", "Mn", "Me"))
_CHAR_WEIGHT: dict[str, int] = {}
_ISSUE_POSITION = attrgetter("position")


def _update_ass_drawing(body: str, drawing: bool, had_drawing: bool) -> tuple[bool, bool]:
    """Track top-level \\p and \\r tags in an ASS override block body."""
    if not _DRAWING_MAYBE_RE.search(body):
        return drawing, had_drawing
    if "\n" not in body and "\\p(" not in body and "\\P(" not in body:
        # Collapse non-nested (...) groups (such as \pos(...) and \t(...))
        # to a non-numeric sentinel so nested backslashes inside parens are
        # ignored while malformed args like \p1(x) still fail float().
        collapsed = _PAREN_GROUP_RE.sub("\x00", body) if "(" in body else body
        if "(" not in collapsed:
            for match in _TOP_DRAWING_TAG_RE.finditer(collapsed):
                p_char = match.group(1)
                if p_char is not None:
                    arg = match.group(2)
                    if not arg:
                        continue
                    if p_char == "P" and ("a" <= arg[0] <= "z" or "A" <= arg[0] <= "Z"):
                        continue
                    try:
                        drawing = float(arg) > 0
                        had_drawing |= drawing
                    except ValueError:
                        pass
                else:
                    if match.group(3) == "r" or not match.group(4):
                        drawing = False
            return drawing, had_drawing
    for tag in parse_override_block(body):
        if tag.name == "p" and tag.args:
            try:
                drawing = float(tag.args[0]) > 0
                had_drawing |= drawing
            except ValueError:
                pass
        elif tag.name == "r":
            drawing = False
    return drawing, had_drawing


def _ass_visible(text: str) -> tuple[str, bool]:
    """Ignore override/comment blocks and drawing runs, tracking top-level p/r."""
    if "{" not in text:
        if "\\" in text:
            text = (text.replace(r"\N", "\n").replace(r"\n", "\n")
                    .replace(r"\h", "\N{NO-BREAK SPACE}"))
        return text, False
    # Fast path for the common case: a single leading {...} override block.
    if text[0] == "{" and text.find("{", 1) == -1:
        close = text.find("}", 1)
        if close != -1:
            drawing, had_drawing = _update_ass_drawing(text[1:close], False, False)
            if drawing:
                return "", had_drawing
            rest = text[close + 1:]
            if "\\" in rest:
                rest = (rest.replace(r"\N", "\n").replace(r"\n", "\n")
                        .replace(r"\h", "\N{NO-BREAK SPACE}"))
            return rest, had_drawing
        if "\\" in text:
            text = (text.replace(r"\N", "\n").replace(r"\n", "\n")
                    .replace(r"\h", "\N{NO-BREAK SPACE}"))
        return text, False
    chunks = []
    drawing = False
    had_drawing = False
    offset = 0
    for block in BLOCK_PATTERN.finditer(text):
        if not drawing and block.start() > offset:
            chunks.append(text[offset:block.start()])
        drawing, had_drawing = _update_ass_drawing(block.group(1), drawing, had_drawing)
        offset = block.end()
    if not drawing and offset < len(text):
        chunks.append(text[offset:])
    if not chunks:
        return "", had_drawing
    result = chunks[0] if len(chunks) == 1 else "".join(chunks)
    if "\\" in result:
        result = (result.replace(r"\N", "\n").replace(r"\n", "\n")
                  .replace(r"\h", "\N{NO-BREAK SPACE}"))
    return result, had_drawing


def visible_text(text: str, fmt: SubtitleFormat = SubtitleFormat.SRT) -> str:
    """Return displayed dialogue without modifying the source text."""
    if fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA):
        text, _ = _ass_visible(text)
    else:
        if "<" in text:
            text = _SRT_TAG.sub("", _SRT_BREAK.sub("\n", text))
        if "&" in text:
            text = html.unescape(text)
    if "\r" in text:
        return text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def _character_count(text: str) -> int:
    if not text:
        return 0
    if text.isascii():
        return len(text)
    weights = _CHAR_WEIGHT
    try:
        return sum(map(weights.__getitem__, text))
    except KeyError:
        if len(weights) > 8192:
            weights.clear()
        for ch in set(text):
            if ch not in weights:
                weights[ch] = (
                    0 if (unicodedata.combining(ch)
                          or unicodedata.category(ch) in _EXCLUDED_CATEGORIES)
                    else 1
                )
        return sum(map(weights.__getitem__, text))


def text_metrics(text: str, duration_ms: int,
                 fmt: SubtitleFormat = SubtitleFormat.SRT) -> TextMetrics:
    clean = visible_text(text, fmt)
    lines = tuple(_character_count(line.strip()) for line in clean.split("\n"))
    count = sum(lines)
    return TextMetrics(clean, count, lines, count * 1000 / duration_ms
                       if duration_ms > 0 else None)


def check_quality(document: SubtitleDocument,
                  settings: QualitySettings | None = None) -> list[QualityIssue]:
    """Check readability and chronological neighbors without mutating entries.

    ASS neighbors are compared within a style and layer, so a sign in a
    different style/layer does not make ordinary dialogue an overlap. Drawing
    only events are excluded; an empty override-only event is still flagged.
    """
    settings = settings or QualitySettings()
    issues: list[QualityIssue] = []
    issues_append = issues.append
    groups: dict = {}
    fmt = document.format
    is_ass = fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA)
    min_duration_ms = settings.min_duration_ms
    max_duration_ms = settings.max_duration_ms
    max_cps = settings.max_cps
    max_chars_per_line = settings.max_chars_per_line
    max_lines = settings.max_lines
    min_gap_ms = settings.min_gap_ms
    check_overlaps = settings.check_overlaps

    for position, entry in enumerate(document.entries):
        if getattr(entry, "is_comment", False):
            continue
        if is_ass:
            clean, had_drawing = _ass_visible(entry.text)
            if had_drawing and (not clean or not clean.strip()):
                continue
            if "\r" in clean:
                clean = clean.replace("\r\n", "\n").replace("\r", "\n")
        else:
            clean = visible_text(entry.text, fmt)

        if "\n" not in clean:
            count = _character_count(clean.strip())
            longest_line = count
            line_count = 1
        else:
            parts = clean.split("\n")
            line_count = len(parts)
            count = 0
            longest_line = 0
            for line in parts:
                line_len = _character_count(line.strip())
                count += line_len
                if line_len > longest_line:
                    longest_line = line_len

        start_ms = entry.start_time.total_milliseconds
        end_ms = entry.end_time.total_milliseconds
        duration_ms = end_ms - start_ms

        if not count:
            issues_append(QualityIssue(position, "text.empty", "Subtitle has no visible text."))
        if duration_ms <= 0:
            issues_append(QualityIssue(position, "timing.invalid_duration",
                                       "End time must be after start time.", "error"))
        else:
            if duration_ms < min_duration_ms:
                issues_append(QualityIssue(position, "timing.too_short",
                    f"Duration {duration_ms / 1000:.3f} s is below "
                    f"{min_duration_ms / 1000:.3f} s."))
            elif duration_ms > max_duration_ms:
                issues_append(QualityIssue(position, "timing.too_long",
                    f"Duration {duration_ms / 1000:.3f} s exceeds "
                    f"{max_duration_ms / 1000:.3f} s."))
            cps = count * 1000 / duration_ms
            if cps > max_cps:
                issues_append(QualityIssue(position, "text.reading_speed",
                    f"Reading speed {cps:.1f} characters/s exceeds {max_cps:g}."))
        if longest_line > max_chars_per_line:
            issues_append(QualityIssue(position, "text.line_length",
                f"Longest line has {longest_line} characters "
                f"(limit {max_chars_per_line})."))
        if line_count > max_lines:
            issues_append(QualityIssue(position, "text.line_count",
                f"Subtitle has {line_count} lines (limit {max_lines})."))
        if duration_ms > 0:
            group = (entry.style or "Default", entry.layer) if is_ass else None
            bucket = groups.get(group)
            if bucket is None:
                groups[group] = [(start_ms, end_ms, position)]
            else:
                bucket.append((start_ms, end_ms, position))

    for entries in groups.values():
        # Furthest end catches containment (a long subtitle spanning many
        # shorter ones), while sorting keeps checks useful for unsorted files.
        furthest = None
        entries.sort()
        for start, end, position in entries:
            if furthest is not None:
                previous_end, previous_position = furthest
                gap = start - previous_end
                if gap < 0 and check_overlaps:
                    issues_append(QualityIssue(position, "timing.overlap",
                        f"Overlaps subtitle {previous_position + 1} by "
                        f"{(min(end, previous_end) - start) / 1000:.3f} s.",
                        related_position=previous_position))
                elif 0 < gap < min_gap_ms:
                    issues_append(QualityIssue(position, "timing.small_gap",
                        f"Gap after subtitle {previous_position + 1} is only {gap} ms "
                        f"(minimum {min_gap_ms} ms).",
                        related_position=previous_position))
            if furthest is None or end > furthest[0]:
                furthest = (end, position)
    issues.sort(key=_ISSUE_POSITION)
    return issues
