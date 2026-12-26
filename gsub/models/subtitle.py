"""
Subtitle data models.

This module defines the core data structures for representing subtitles.
"""

from dataclasses import dataclass, field
from typing import Optional, List, Dict
from enum import Enum
import copy
import itertools
import math


_ENTRY_TRACKING_ID_COUNTER = itertools.count(1)


class _EntryIdentity:
    """Unique, copy-preserving identity token for a :class:`SubtitleEntry`.

    Sharing the same token across ``copy.copy`` / ``copy.deepcopy`` lets undo
    snapshots preserve entry identity while keeping weakref finalizers alive
    until the last live copy of an entry is garbage-collected.
    """

    __slots__ = ("id", "__weakref__")

    def __init__(self, entry_id: int) -> None:
        self.id = entry_id

    def __copy__(self) -> "_EntryIdentity":
        return self

    def __deepcopy__(self, memo) -> "_EntryIdentity":
        return self

    def __reduce__(self):
        return (_EntryIdentity, (self.id,))


def _next_entry_identity() -> _EntryIdentity:
    """Allocate a fresh, monotonically increasing :class:`_EntryIdentity`."""
    return _EntryIdentity(next(_ENTRY_TRACKING_ID_COUNTER))


class SubtitleFormat(Enum):
    """Supported subtitle formats."""
    SRT = "srt"
    ASS = "ass"
    SSA = "ssa"
    VTT = "vtt"


_SSA_TO_ASS_ALIGNMENT = {
    1: 1,
    2: 2,
    3: 3,
    5: 7,
    6: 8,
    7: 9,
    9: 4,
    10: 5,
    11: 6,
}
_ASS_TO_SSA_ALIGNMENT = {v: k for k, v in _SSA_TO_ASS_ALIGNMENT.items()}


def sanitize_ass_field(value: Optional[str]) -> str:
    """Sanitize a field value for comma-delimited ASS/SSA lines."""
    return (value or "").replace(",", ";").replace("\n", " ").replace("\r", "")


@dataclass
class TimeCode:
    """Represents a timecode with millisecond precision."""
    hours: int = 0
    minutes: int = 0
    seconds: int = 0
    milliseconds: int = 0
    
    @property
    def total_milliseconds(self) -> int:
        """Convert timecode to total milliseconds."""
        return (self.hours * 3600000 + 
                self.minutes * 60000 + 
                self.seconds * 1000 + 
                self.milliseconds)
    
    @classmethod
    def from_milliseconds(cls, ms: int) -> 'TimeCode':
        """Create a TimeCode from total milliseconds."""
        hours = ms // 3600000
        ms %= 3600000
        minutes = ms // 60000
        ms %= 60000
        seconds = ms // 1000
        milliseconds = ms % 1000
        return cls(hours, minutes, seconds, milliseconds)
    
    def __str__(self) -> str:
        """Format as HH:MM:SS,mmm (SRT format)."""
        return f"{self.hours:02d}:{self.minutes:02d}:{self.seconds:02d},{self.milliseconds:03d}"
    
    def to_ass_format(self) -> str:
        """Format as H:MM:SS.cc (ASS format, centiseconds)."""
        centiseconds = self.milliseconds // 10
        return f"{self.hours}:{self.minutes:02d}:{self.seconds:02d}.{centiseconds:02d}"


@dataclass
class ASSStyle:
    """ASS subtitle style definition."""
    name: str = "Default"
    fontname: str = "Arial"
    fontsize: int = 20
    primary_color: str = "&H00FFFFFF"  # White
    secondary_color: str = "&H00000000"  # Black
    outline_color: str = "&H00000000"   # Black
    back_color: str = "&H00000000"      # Black
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strikeout: bool = False
    scale_x: float = 100.0
    scale_y: float = 100.0
    spacing: float = 0.0
    angle: float = 0.0
    border_style: int = 1
    outline: float = 2.0
    shadow: float = 0.0
    alignment: int = 2  # Bottom center
    margin_l: int = 10
    margin_r: int = 10
    margin_v: int = 10
    encoding: int = 1
    
    @staticmethod
    def _fmt_num(value) -> str:
        """Format a numeric style field without a spurious '.0' for integers."""
        f = float(value)
        if f.is_integer():
            return str(int(f))
        return str(f)

    def to_fields(self) -> Dict[str, str]:
        """Return the style as a lowercased field-name -> raw-string dict.

        This is the exact inverse of :meth:`from_fields`: the values are the
        strings as they would appear in a Style line, so
        ``ASSStyle.from_fields(style.to_fields())`` round-trips losslessly.
        """
        return {
            'name': self.name,
            'fontname': self.fontname,
            'fontsize': str(self.fontsize),
            'primarycolour': self.primary_color,
            'secondarycolour': self.secondary_color,
            'outlinecolour': self.outline_color,
            'backcolour': self.back_color,
            'bold': '-1' if self.bold else '0',
            'italic': '-1' if self.italic else '0',
            'underline': '-1' if self.underline else '0',
            'strikeout': '-1' if self.strikeout else '0',
            'scalex': self._fmt_num(self.scale_x),
            'scaley': self._fmt_num(self.scale_y),
            'spacing': self._fmt_num(self.spacing),
            'angle': self._fmt_num(self.angle),
            'borderstyle': str(self.border_style),
            'outline': self._fmt_num(self.outline),
            'shadow': self._fmt_num(self.shadow),
            'alignment': str(self.alignment),
            'marginl': str(self.margin_l),
            'marginr': str(self.margin_r),
            'marginv': str(self.margin_v),
            'encoding': str(self.encoding),
        }

    def to_ass_string(self) -> str:
        """Convert style to ASS format string."""
        bold_val = -1 if self.bold else 0
        italic_val = -1 if self.italic else 0
        underline_val = -1 if self.underline else 0
        strikeout_val = -1 if self.strikeout else 0

        return (f"Style: {sanitize_ass_field(self.name)},{sanitize_ass_field(self.fontname)},{self.fontsize},"
                f"{self.primary_color},{self.secondary_color},"
                f"{self.outline_color},{self.back_color},"
                f"{bold_val},{italic_val},{underline_val},{strikeout_val},"
                f"{self._fmt_num(self.scale_x)},{self._fmt_num(self.scale_y)},"
                f"{self._fmt_num(self.spacing)},{self._fmt_num(self.angle)},"
                f"{self.border_style},{self._fmt_num(self.outline)},"
                f"{self._fmt_num(self.shadow)},"
                f"{self.alignment},{self.margin_l},{self.margin_r},{self.margin_v},"
                f"{self.encoding}")

    def to_ssa_string(self) -> str:
        """Convert style to SSA v4 (18-column) format string."""
        from gsub.utils import parse_ass_color

        bold_val = -1 if self.bold else 0
        italic_val = -1 if self.italic else 0
        ssa_alignment = _ASS_TO_SSA_ALIGNMENT.get(self.alignment, 2)
        parsed_primary = parse_ass_color(self.primary_color)
        alpha_level = parsed_primary[3] if parsed_primary is not None else 0

        return (f"Style: {sanitize_ass_field(self.name)},{sanitize_ass_field(self.fontname)},{self.fontsize},"
                f"{self.primary_color},{self.secondary_color},"
                f"{self.outline_color},{self.back_color},"
                f"{bold_val},{italic_val},"
                f"{self.border_style},{self._fmt_num(self.outline)},"
                f"{self._fmt_num(self.shadow)},"
                f"{ssa_alignment},{self.margin_l},{self.margin_r},{self.margin_v},"
                f"{alpha_level},{self.encoding}")

    # ------------------------------------------------------------------
    # Defensive coercion / sanitization
    #
    # ASS files in the wild (or hand-edited ones) sometimes contain invalid
    # or extreme values that make subtitles render wrong or even crash the
    # parser. These helpers coerce each field to a valid value and record a
    # human-readable note in `warnings` when a correction was made. Both the
    # ASS parser and the styles editor rely on this so behaviour is consistent.
    # ------------------------------------------------------------------

    @staticmethod
    def _coerce_int(raw, default, lo=None, hi=None, warnings=None, label=""):
        try:
            val = int(round(float(raw)))
        except (ValueError, TypeError):
            if warnings is not None and raw not in (None, ""):
                warnings.append(f"{label}: '{raw}' is not a valid integer, using {default}")
            return default
        if lo is not None and val < lo:
            if warnings is not None:
                warnings.append(f"{label}: {val} is below {lo}, clamped to {lo}")
            return lo
        if hi is not None and val > hi:
            if warnings is not None:
                warnings.append(f"{label}: {val} is above {hi}, clamped to {hi}")
            return hi
        return val

    @staticmethod
    def _coerce_float(raw, default, lo=None, hi=None, warnings=None, label=""):
        try:
            val = float(raw)
        except (ValueError, TypeError):
            if warnings is not None and raw not in (None, ""):
                warnings.append(f"{label}: '{raw}' is not a valid number, using {default}")
            return default
        if not math.isfinite(val):
            if warnings is not None:
                warnings.append(f"{label}: non-finite value, using {default}")
            return default
        if lo is not None and val < lo:
            if warnings is not None:
                warnings.append(f"{label}: {val} is below {lo}, clamped to {lo}")
            return lo
        if hi is not None and val > hi:
            if warnings is not None:
                warnings.append(f"{label}: {val} is above {hi}, clamped to {hi}")
            return hi
        return val

    @classmethod
    def from_fields(cls, fields: Dict[str, str], *, name_hint: str = "Style",
                    warnings: Optional[List[str]] = None,
                    ssa_v4: bool = False) -> 'ASSStyle':
        """Build an ASSStyle from a mapping of lowercased field name -> raw string.

        Every value is coerced and clamped to a valid range; corrections are
        appended to ``warnings`` (a list of human-readable strings). This never
        raises on bad input and always returns a usable style.
        """
        raw = fields or {}

        def label(key: str) -> str:
            return f"Style '{raw.get('name') or name_hint}': {key}"

        def coerce_scale(value, default: float, which: str) -> float:
            # Scales: any positive value is valid (fansub logo/sign styling
            # uses scales in the thousands). Only reset to 100 for
            # non-positive or non-finite input, which would break rendering.
            scale = cls._coerce_float(value, default, warnings=warnings,
                                      label=label(which))
            if scale <= 0:
                if warnings is not None:
                    warnings.append(
                        f"{label(which)}: {scale} is invalid, reset to {default:g}")
                return default
            return scale

        name = (raw.get("name") or "").strip() or name_hint
        fontname = (raw.get("fontname") or "").strip() or "Arial"

        style = cls()
        style.name = name
        style.fontname = fontname
        style.fontsize = cls._coerce_int(
            raw.get("fontsize"), 20, 1, 10000, warnings, label("Font Size"))

        # Colours are passed through untouched (except SSA v4 decimal integer
        # colours such as '16777215', which normalize to '&HAABBGGRR'); the
        # editor degrades gracefully on unparseable colour strings, so we
        # don't risk silent data loss here.
        def normalize_ssa_color(
            raw_val: Optional[str], default: str, *, allow_6digit: bool = False
        ) -> str:
            val = (raw_val or default).strip()
            if not ssa_v4 or not val:
                return val
            s = val
            if s[0] in ("+", "-"):
                is_dec = len(s) > 1 and s[1:].isdigit()
            else:
                is_dec = s.isdigit()
            if is_dec:
                num = int(s)
                if -2147483648 <= num <= 0xFFFFFFFF:
                    u = num & 0xFFFFFFFF
                    if allow_6digit and 0 <= num <= 0xFFFFFF:
                        return f"&H{u:06X}"
                    return f"&H{u:08X}"
            return val

        primary_was_decimal = ssa_v4 and (
            (raw.get("primarycolour") or "").strip().lstrip("+-").isdigit()
        )
        style.primary_color = normalize_ssa_color(
            raw.get("primarycolour"), "&H00FFFFFF", allow_6digit=True
        )
        style.secondary_color = normalize_ssa_color(raw.get("secondarycolour"), "&H00000000")
        outline_raw = raw.get("outlinecolour")
        if ssa_v4 and not outline_raw:
            outline_raw = raw.get("tertiarycolour")
        style.outline_color = normalize_ssa_color(outline_raw, "&H00000000")
        style.back_color = normalize_ssa_color(raw.get("backcolour"), "&H00000000")

        if ssa_v4 and raw.get("alphalevel") not in (None, ""):
            alpha_val = cls._coerce_int(
                raw.get("alphalevel"), 0, 0, 255, warnings, label("AlphaLevel"))
            pc_upper = style.primary_color.upper()
            if pc_upper.startswith("&H"):
                hex_body = pc_upper[2:]
                if hex_body.endswith("&"):
                    hex_body = hex_body[:-1]
                if len(hex_body) == 6 and all(c in "0123456789ABCDEF" for c in hex_body):
                    style.primary_color = f"&H{alpha_val:02X}{hex_body}"
        elif primary_was_decimal and len(style.primary_color) == 8 and style.primary_color.startswith("&H"):
            style.primary_color = f"&H00{style.primary_color[2:]}"

        # Boolean flags: ASS uses -1/0, but some editors use 1/0. Non-zero = on.
        style.bold = cls._coerce_int(raw.get("bold"), 0, warnings=warnings,
                                     label=label("Bold")) != 0
        style.italic = cls._coerce_int(raw.get("italic"), 0, warnings=warnings,
                                       label=label("Italic")) != 0
        style.underline = cls._coerce_int(raw.get("underline"), 0, warnings=warnings,
                                          label=label("Underline")) != 0
        style.strikeout = cls._coerce_int(raw.get("strikeout"), 0, warnings=warnings,
                                          label=label("StrikeOut")) != 0

        style.scale_x = coerce_scale(raw.get("scalex"), 100.0, "ScaleX")
        style.scale_y = coerce_scale(raw.get("scaley"), 100.0, "ScaleY")

        style.spacing = cls._coerce_float(
            raw.get("spacing"), 0.0, -100.0, 100.0, warnings, label("Spacing"))
        style.angle = cls._coerce_float(
            raw.get("angle"), 0.0, -360.0, 360.0, warnings, label("Angle"))

        # BorderStyle: only 1 (outline+shadow) and 3 (opaque box) are valid.
        border_style = cls._coerce_int(raw.get("borderstyle"), 1, warnings=warnings,
                                       label=label("BorderStyle"))
        if border_style not in (1, 3):
            if warnings is not None:
                warnings.append(f"{label('BorderStyle')}: {border_style} is invalid, reset to 1")
            border_style = 1
        style.border_style = border_style

        style.outline = cls._coerce_float(
            raw.get("outline"), 2.0, 0.0, 20.0, warnings, label("Outline"))
        style.shadow = cls._coerce_float(
            raw.get("shadow"), 0.0, 0.0, 20.0, warnings, label("Shadow"))

        # Alignment: ASS grid is 1-9; map SSA v4 alignments first when requested.
        raw_align = raw.get("alignment")
        if ssa_v4 and raw_align not in (None, ""):
            try:
                ssa_align = int(round(float(raw_align)))
            except (ValueError, TypeError):
                style.alignment = cls._coerce_int(
                    raw_align, 2, 1, 9, warnings, label("Alignment"))
            else:
                if ssa_align in _SSA_TO_ASS_ALIGNMENT:
                    style.alignment = _SSA_TO_ASS_ALIGNMENT[ssa_align]
                else:
                    if warnings is not None:
                        warnings.append(
                            f"{label('Alignment')}: invalid SSA v4 alignment "
                            f"{ssa_align}, reset to 2"
                        )
                    style.alignment = 2
        else:
            style.alignment = cls._coerce_int(
                raw_align, 2, 1, 9, warnings, label("Alignment"))

        style.margin_l = cls._coerce_int(
            raw.get("marginl"), 10, 0, 9999, warnings, label("MarginL"))
        style.margin_r = cls._coerce_int(
            raw.get("marginr"), 10, 0, 9999, warnings, label("MarginR"))
        style.margin_v = cls._coerce_int(
            raw.get("marginv"), 10, 0, 9999, warnings, label("MarginV"))

        # -1 enables libass whole-text layout (ASS_FEATURE_WHOLE_TEXT_LAYOUT),
        # preserving RTL word order across mid-line override tags.
        style.encoding = cls._coerce_int(
            raw.get("encoding"), 1, -1, 255, warnings, label("Encoding"))

        return style


@dataclass
class SubtitleEntry:
    """Represents a single subtitle entry."""
    index: int
    start_time: TimeCode
    end_time: TimeCode
    text: str
    style: Optional[str] = None  # For ASS format
    # Per-entry margin overrides (ASS format)
    margin_l: int = 0  # Left margin override (0 = use style default)
    margin_r: int = 0  # Right margin override (0 = use style default)
    margin_v: int = 0  # Vertical margin override (0 = use style default)
    layer: int = 0  # ASS layer number
    actor: str = ""  # ASS "Name" field (spec calls it "Actor")
    effect: str = ""  # ASS effect
    is_comment: bool = False  # ASS/SSA Comment: line (non-rendered)
    cue_settings: str = ""  # WebVTT cue settings
    identifier: str = ""  # WebVTT optional cue identifier
    
    def __post_init__(self):
        """Ensure text doesn't have leading/trailing whitespace lines."""
        self.text = self.text.strip()
        # Non-dataclass instance attribute so dataclasses.fields/asdict,
        # __eq__, __repr__, and recovery serialization remain unaffected.
        self._tracking_token = _next_entry_identity()

    def reset_tracking_id(self) -> int:
        """Assign a fresh identity token (e.g. for newly derived split/merged cues)."""
        self._tracking_token = _next_entry_identity()
        return self._tracking_token.id
    
    @property
    def duration_ms(self) -> int:
        """Get the duration of this subtitle in milliseconds."""
        return self.end_time.total_milliseconds - self.start_time.total_milliseconds
    
    def shift_time(self, offset_ms: int):
        """Shift both start and end times by the given offset in milliseconds."""
        new_start_ms = max(0, self.start_time.total_milliseconds + offset_ms)
        new_end_ms = max(0, self.end_time.total_milliseconds + offset_ms)
        
        self.start_time = TimeCode.from_milliseconds(new_start_ms)
        self.end_time = TimeCode.from_milliseconds(new_end_ms)


@dataclass
class SubtitleDocument:
    """Represents a complete subtitle document."""
    format: SubtitleFormat
    entries: List[SubtitleEntry] = field(default_factory=list)
    styles: List[ASSStyle] = field(default_factory=list)  # For ASS format
    metadata: Dict[str, str] = field(default_factory=dict)  # [Script Info]
    # Preserve [Script Info] layout so re-saving doesn't churn the file:
    # keep the original key order and any ';' comment lines.
    script_info_order: List[str] = field(default_factory=list)
    script_info_comments: List[str] = field(default_factory=list)
    aegisub_project_garbage: Dict[str, str] = field(default_factory=dict)  # [Aegisub Project Garbage]
    modified: bool = False
    file_path: Optional[str] = None
    extra_sections: Dict[str, List[str]] = field(default_factory=dict)
    encoding: str = "utf-8"
    
    def add_entry(self, entry: SubtitleEntry):
        """Add a subtitle entry to the document."""
        self.entries.append(entry)
        self.reindex()
        self.modified = True
    
    def remove_entry(self, index: int):
        """Remove a subtitle entry by index."""
        if 0 <= index < len(self.entries):
            self.entries.pop(index)
            self.reindex()
            self.modified = True
    
    def reindex(self):
        """Reindex all subtitle entries sequentially."""
        for i, entry in enumerate(self.entries, start=1):
            entry.index = i
    
    def sort_by_time(self):
        """Sort entries by start time."""
        self.entries.sort(key=lambda e: e.start_time.total_milliseconds)
        self.reindex()
        self.modified = True
    
    def get_style_by_name(self, name: str) -> Optional[ASSStyle]:
        """Get an ASS style by name."""
        for style in self.styles:
            if style.name == name:
                return style
        return None

    # --- ASS/SSA metadata helpers ---
    def set_metadata(self, key: str, value: str) -> None:
        """Set a metadata key/value (ASS/SSA Script Info).

        This marks the document modified.
        """
        if key is None:
            raise ValueError("metadata key must not be None")
        key = str(key).strip()
        if not key:
            raise ValueError("metadata key must not be empty")
        self.metadata[key] = "" if value is None else str(value)
        self.modified = True

    def remove_metadata(self, key: str) -> None:
        """Remove a metadata key if present."""
        if key in self.metadata:
            del self.metadata[key]
            self.modified = True

    # --- Aegisub Project Garbage helpers ---
    def set_aegisub_garbage(self, key: str, value: str) -> None:
        """Set a key/value in [Aegisub Project Garbage]."""
        if key is None:
            raise ValueError("aegisub key must not be None")
        key = str(key).strip()
        if not key:
            raise ValueError("aegisub key must not be empty")
        self.aegisub_project_garbage[key] = "" if value is None else str(value)
        self.modified = True

    def remove_aegisub_garbage(self, key: str) -> None:
        """Remove a key from [Aegisub Project Garbage] if present."""
        if key in self.aegisub_project_garbage:
            del self.aegisub_project_garbage[key]
            self.modified = True

    # --- ASS style helpers ---
    def upsert_style(self, style: ASSStyle) -> Optional[ASSStyle]:
        """Insert or update a style by name.

        Returns the previous style if replaced, else None.
        """
        if style is None:
            raise ValueError("style must not be None")
        if not style.name or not str(style.name).strip():
            raise ValueError("style.name must not be empty")

        for idx, existing in enumerate(self.styles):
            if existing.name == style.name:
                old = copy.deepcopy(existing)
                self.styles[idx] = copy.deepcopy(style)
                self.modified = True
                return old

        self.styles.append(copy.deepcopy(style))
        self.modified = True
        return None

    def rename_style(self, old_name: str, new_name: str) -> None:
        """Rename a style and update dialogue entries referencing it."""
        old_name = (old_name or "").strip()
        new_name = (new_name or "").strip()
        if not old_name or not new_name:
            raise ValueError("style names must not be empty")
        if old_name == new_name:
            return

        if self.get_style_by_name(new_name) is not None:
            raise ValueError(f"style '{new_name}' already exists")

        style = self.get_style_by_name(old_name)
        if style is None:
            raise KeyError(f"style '{old_name}' not found")

        style.name = new_name
        for entry in self.entries:
            if entry.style == old_name:
                entry.style = new_name
        self.modified = True

    def remove_style(self, name: str, fallback: str = "Default") -> Optional[ASSStyle]:
        """Remove a style by name.

        Any dialogue entries using the removed style are switched to `fallback`.
        Returns the removed style, or None if not found.
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("style name must not be empty")

        removed = None
        for idx, style in enumerate(list(self.styles)):
            if style.name == name:
                removed = self.styles.pop(idx)
                break

        if removed is None:
            return None

        # Ensure fallback exists
        if fallback and self.get_style_by_name(fallback) is None:
            self.styles.append(ASSStyle(name=fallback))

        for entry in self.entries:
            if entry.style == name:
                entry.style = fallback

        # Always keep at least one style
        if not self.styles:
            self.styles.append(ASSStyle())

        self.modified = True
        return copy.deepcopy(removed)
