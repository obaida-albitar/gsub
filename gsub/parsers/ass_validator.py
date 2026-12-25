"""Headless compatibility validator for ASS/SSA subtitle documents.

Pure Python (no GTK/GLib) so it can be unit-tested without a display.
Checks colours, fonts, scales, Arabic spacing, emoji, override tags and
position bounds, returning a list of :class:`CompatIssue`.
"""

import re
import threading
import unicodedata
import weakref
from enum import Enum
from dataclasses import dataclass
from typing import Optional, List, Iterable, Dict, Tuple

from gsub.parsers.ass_tags import (
    BLOCK_PATTERN,
    extract_override_tags,
    parse_override_block,
    parse_tag_segment,
    has_unbalanced_braces,
    RENDERER_DEPENDENT_TAGS,
    _advance_paren_depth,
)
from gsub.text_operations import SRT_BREAK_RE, SRT_CONTAINER_TAGS
from gsub.utils import parse_ass_color, is_valid_ass_color, format_ass_color
from gsub.models import SubtitleDocument, SubtitleFormat, ASSStyle


SCALE_MIN_WARN = 10.0
BLUR_MAX_WARN = 10.0

# Map an ASS color field name (as it appears in a Style line) to the
# ASSStyle attribute used by the editor.
COLOR_FIELD_ATTR = {
    "PrimaryColour": "primary_color",
    "SecondaryColour": "secondary_color",
    "OutlineColour": "outline_color",
    "BackColour": "back_color",
}

# Safe replacement colors used by the automatic fix for unknown/invalid colors.
DEFAULT_COLORS = {
    "primary_color": "&H00FFFFFF",
    "secondary_color": "&H00000000",
    "outline_color": "&H00000000",
    "back_color": "&H00000000",
}

_ARABIC_RANGES = (
    (0x0590, 0x05FF),  # Hebrew
    (0x0600, 0x06FF),  # Arabic
    (0x0750, 0x077F),  # Arabic Supplement
    (0x08A0, 0x08FF),  # Arabic Extended-A
    (0x0700, 0x074F),  # Syriac
    (0x0780, 0x07BF),  # Thaana
    (0x07C0, 0x07FF),  # N'Ko
)
_EMOJI_RANGES = (
    (0x1F300, 0x1FAFF),  # symbols & pictographs
    (0x2600, 0x26FF),    # misc symbols
    (0x2700, 0x27BF),    # dingbats
    (0x1F000, 0x1F0FF),  # mahjong / playing cards
    (0x1F1E6, 0x1F1FF),  # regional indicators
    (0xFE0F, 0xFE0F),    # variation selector-16
)

ARABIC_RE = re.compile(
    "[" + "".join(f"{chr(a)}-{chr(b)}" for a, b in _ARABIC_RANGES) + "]"
)
EMOJI_RE = re.compile(
    "[" + "".join(f"{chr(a)}-{chr(b)}" for a, b in _EMOJI_RANGES) + "]"
)

# Both tag spellings are legal ASS: parenthesized ``\blur(20)`` and bare
# ``\blur20``. The validator flags both, so the fix helpers must handle both.
_NUM = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
_BLUR_RE = re.compile(rf"\\blur(?:\(\s*({_NUM})\s*\)|({_NUM}))", re.IGNORECASE)
_FSP_RE = re.compile(rf"\\fsp(?:\([^)]*\)|{_NUM})", re.IGNORECASE)


def _is_nonzero_fsp(arg: Optional[str]) -> bool:
    """Return True if an ``\\fsp`` argument represents a non-zero spacing value."""
    if arg is None:
        return False
    s = arg.strip()
    if not s or s == "0":
        return False
    try:
        return float(s) != 0.0
    except ValueError:
        return True


def _parse_ssa_decimal_color(value: str) -> Optional[Tuple[int, int, int, int]]:
    """Parse an SSA v4 decimal integer color (e.g. '16777215') as (r, g, b, a)."""
    if not value:
        return None
    s = value.strip()
    if not s:
        return None
    if s[0] in ("+", "-"):
        if len(s) == 1 or not s[1:].isdigit():
            return None
    elif not s.isdigit():
        return None
    num = int(s)
    if num < -2147483648 or num > 0xFFFFFFFF:
        return None
    u = num & 0xFFFFFFFF
    aa = (u >> 24) & 0xFF
    bb = (u >> 16) & 0xFF
    gg = (u >> 8) & 0xFF
    rr = u & 0xFF
    return (rr, gg, bb, aa)


def fix_color(fix: dict, style: ASSStyle) -> str:
    """Compute the replacement color string for a ``color.*`` fix.

    For ``unknown_format`` this returns a safe default for the field; for
    ``invisible_text`` (alpha given) it keeps the RGB but sets alpha to the
    requested value (0 = opaque).
    """
    field = fix["field"]
    if fix.get("alpha") is not None:
        raw_val = getattr(style, field)
        parsed = parse_ass_color(raw_val) or _parse_ssa_decimal_color(raw_val)
        if parsed is None:
            return DEFAULT_COLORS.get(field, "&H00FFFFFF")
        r, g, b, _ = parsed
        return format_ass_color(r, g, b, fix["alpha"])
    return DEFAULT_COLORS.get(field, "&H00FFFFFF")


def clamp_blur(text: str, max_blur: float = BLUR_MAX_WARN) -> str:
    """Clamp every ``\\blur`` value inside ``{...}`` override blocks to ``max_blur``.

    Handles both the ``\\blur(N)`` and bare ``\\blurN`` spellings; clamped
    values are always rewritten in the canonical ``\\blur(N)`` form. Text
    outside ``{...}`` blocks is never modified.
    """
    def _repl(m: "re.Match") -> str:
        val = float(m.group(1) if m.group(1) is not None else m.group(2))
        if val > max_blur:
            return f"\\blur({max_blur:g})"
        return m.group(0)

    if "{" not in text:
        return text
    return BLOCK_PATTERN.sub(lambda bm: "{" + _BLUR_RE.sub(_repl, bm.group(1)) + "}", text)


def strip_fsp(text: str) -> str:
    """Remove ``\\fsp`` overrides inside ``{...}`` override blocks."""
    if "{" not in text:
        return text
    return BLOCK_PATTERN.sub(lambda bm: "{" + _FSP_RE.sub("", bm.group(1)) + "}", text)


class CompatSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass
class CompatIssue:
    severity: CompatSeverity
    code: str
    message: str
    location: str
    suggestion: Optional[str] = None
    # When set, the issue has a deterministic automatic fix; `fix` is a small
    # dict describing it (see the helpers below) and the UI shows a Fix button.
    fix: Optional[dict] = None
    # 1-based entry index when the issue belongs to a dialogue/subtitle entry.
    entry_index: Optional[int] = None


_VALIDATOR_TAG_NAMES = RENDERER_DEPENDENT_TAGS | frozenset({
    "fsp", "pos", "move", "an", "a", "b", "blur", "clip", "c", "1c", "2c", "3c", "4c",
})
_VALIDATOR_FIRST_UPPER = frozenset(n[0].upper() for n in _VALIDATOR_TAG_NAMES)
_COORD_TAG_NAMES = frozenset({"pos", "move", "clip", "iclip", "org"})
_INLINE_COLOR_TAG_NAMES = frozenset({"c", "1c", "2c", "3c", "4c"})
_STRAY_ASS_BLOCK_RE = re.compile(r"\{[^{}]*\\[^{}]*\}")
_SRT_TAG_TOKEN_RE = re.compile(r"</?([A-Za-z][\w.:-]*)(?:\s[^<>]*)?/?>")

# Inline visual/rendering override tags that split libass shaping runs and
# reverse RTL word order unless Encoding = -1 (ASS_FEATURE_WHOLE_TEXT_LAYOUT).
# Note: \fsp is intentionally excluded because non-zero \fsp on Arabic/Hebrew
# is already flagged and stripped by ``text.arabic_spacing`` (Encoding = -1
# does not fix broken cursive joining caused by letter spacing).
_RTL_INLINE_STYLE_TAGS = frozenset({
    "c", "1c", "2c", "3c", "4c",
    "alpha", "1a", "2a", "3a", "4a",
    "b", "i", "u", "s", "fn", "fs",
    "bord", "xbord", "ybord",
    "shad", "xshad", "yshad",
    "blur", "be",
    "fscx", "fscy", "fr", "frz", "frx", "fry", "fax", "fay",
    "k", "kf", "ko", "kt",
    "r",
})


def _has_strong_rtl(text: str) -> bool:
    """Return True if ``text`` contains a visible strong RTL character (R/AL)."""
    for ch in text:
        if (
            ord(ch) >= 0x0590
            and unicodedata.bidirectional(ch) in ("R", "AL")
            and unicodedata.category(ch) != "Cf"
        ):
            return True
    return False


def _tags_have_rtl_style(tags) -> bool:
    """Return True if any parsed tag (or nested ``\\t`` child) affects inline style."""
    for tag in tags:
        if tag.name in _RTL_INLINE_STYLE_TAGS:
            return True
        if tag.name == "t" and tag.children and _tags_have_rtl_style(tag.children):
            return True
    return False


def _has_visible_text(chunk: str, include_punctuation: bool) -> bool:
    """Return True if ``chunk`` contains visible characters (or alnum only)."""
    if include_punctuation:
        return any(
            not ch.isspace() and unicodedata.category(ch) != "Cf"
            for ch in chunk
        )
    return any(ch.isalnum() for ch in chunk)


def _analyze_rtl_inline_styles(
    text: str,
    base_style_name: Optional[str],
    base_encoding: int,
    style_encodings: Dict[str, int],
    *,
    include_punctuation: bool = False,
) -> Tuple[bool, List[str]]:
    """Analyze ``text`` for RTL visible runs split by mid-line style overrides.

    Returns ``(needs_fix, affected_style_names)`` where ``needs_fix`` is True
    when at least one RTL visual line is split by a mid-line visual override
    while its effective ASS encoding is not ``-1``, and ``affected_style_names``
    lists the distinct style names (in encounter order) whose ``Encoding``
    would need to be set to ``-1`` to preserve RTL layout in libass.
    """
    if "{" not in text or text.isascii():
        return False, []
    if not _has_strong_rtl(text):
        return False, []

    base_is_minus1 = base_encoding == -1
    n = len(text)
    pos = 0
    drawing = False
    effective_is_minus1 = base_is_minus1
    active_style = base_style_name
    # Each visual line holds ("text", chunk, effective_is_minus1, active_style)
    # or ("block",).
    lines: List[List[tuple]] = [[]]

    while pos < n:
        ch = text[pos]
        if ch == "\n":
            lines.append([])
            pos += 1
            continue
        if ch == "{":
            close = text.find("}", pos + 1)
            if close != -1 and "{" not in text[pos + 1:close]:
                body = text[pos + 1:close]
                has_visual = False
                if "\\" in body:
                    tags = parse_override_block(body, recursive=True)
                    has_visual = _tags_have_rtl_style(tags)
                    for tag in tags:
                        name = tag.name
                        if name == "p":
                            if not tag.args or not tag.args[0].strip():
                                drawing = False
                            else:
                                try:
                                    drawing = int(float(tag.args[0].strip())) >= 1
                                except ValueError:
                                    pass
                        elif name == "fe":
                            if tag.args and tag.args[0].strip():
                                try:
                                    effective_is_minus1 = (
                                        int(round(float(tag.args[0].strip()))) == -1
                                    )
                                    active_style = None
                                except ValueError:
                                    pass
                            else:
                                effective_is_minus1 = base_is_minus1
                                active_style = base_style_name
                        elif name == "r":
                            drawing = False
                            if tag.args and tag.args[0].strip():
                                target = tag.args[0].strip()
                                if target in style_encodings:
                                    effective_is_minus1 = style_encodings[target] == -1
                                    active_style = target
                                else:
                                    effective_is_minus1 = False
                                    active_style = None
                            else:
                                effective_is_minus1 = base_is_minus1
                                active_style = base_style_name
                if has_visual:
                    lines[-1].append(("block",))
                pos = close + 1
                continue
        if drawing:
            next_nl = text.find("\n", pos)
            next_brace = text.find("{", pos + 1 if ch == "{" else pos)
            end = n
            if next_nl != -1:
                end = min(end, next_nl)
            if next_brace != -1:
                end = min(end, next_brace)
            pos = end
            continue
        if ch == "\\" and pos + 1 < n and text[pos + 1] in ("N", "n"):
            lines.append([])
            pos += 2
            continue
        if ch == "\\" and pos + 1 < n and text[pos + 1] == "h":
            lines[-1].append(("text", "\u00a0", effective_is_minus1, active_style))
            pos += 2
            continue

        start = pos
        search_from = pos + 1 if ch in ("{", "\\") else pos
        next_nl = text.find("\n", search_from)
        next_brace = text.find("{", search_from)
        end = n
        if next_nl != -1:
            end = min(end, next_nl)
        if next_brace != -1:
            end = min(end, next_brace)
        esc = text.find("\\", search_from, end)
        while esc != -1:
            if esc + 1 < n and text[esc + 1] in ("N", "n", "h"):
                end = esc
                break
            esc = text.find("\\", esc + 1, end)
        lines[-1].append(("text", text[start:end], effective_is_minus1, active_style))
        pos = end

    needs_fix = False
    affected: List[str] = []
    seen: set[str] = set()
    for items in lines:
        if not items or not any(item[0] == "block" for item in items):
            continue
        first_vis = -1
        last_vis = -1
        all_minus1 = True
        has_rtl = False
        line_styles: List[str] = []
        for i, item in enumerate(items):
            if item[0] == "text":
                chunk = item[1]
                if _has_visible_text(chunk, include_punctuation):
                    if first_vis == -1:
                        first_vis = i
                    last_vis = i
                    if not item[2]:
                        all_minus1 = False
                        if item[3] is not None:
                            line_styles.append(item[3])
                    if not has_rtl and _has_strong_rtl(chunk):
                        has_rtl = True
        if not has_rtl or all_minus1 or first_vis == -1 or first_vis == last_vis:
            continue
        if any(items[i][0] == "block" for i in range(first_vis + 1, last_vis)):
            needs_fix = True
            for sname in line_styles:
                if sname not in seen:
                    seen.add(sname)
                    affected.append(sname)
    return needs_fix, affected


def _entry_needs_rtl_encoding(
    text: str,
    style_encoding: int,
    rtl_encoding_styles: frozenset,
    *,
    include_punctuation: bool = False,
) -> bool:
    """Return True if ``text`` has RTL visible text split by mid-line style
    overrides while effective ASS encoding is not ``-1``.
    """
    if style_encoding == -1 or "{" not in text or text.isascii():
        return False
    style_encodings = {name: -1 for name in rtl_encoding_styles}
    needs_fix, _affected = _analyze_rtl_inline_styles(
        text,
        None,
        style_encoding,
        style_encodings,
        include_punctuation=include_punctuation,
    )
    return needs_fix


def find_styles_needing_rtl_encoding(
    text: str,
    style_name: Optional[str],
    styles: Iterable[ASSStyle],
    *,
    include_punctuation: bool = False,
) -> List[str]:
    """Return style names whose ``Encoding`` must be ``-1`` for ``text``.

    Handles both the entry's resolved style and any mid-line ``\\rStyle``
    reset targets whose ``Encoding`` is not ``-1``. When ``styles`` is empty,
    returns ``[style_name or "Default"]`` if ``text`` needs RTL layout.
    """
    if "{" not in text or text.isascii():
        return []
    style_list = list(styles or ())
    style_by_name: Dict[str, ASSStyle] = {}
    style_encodings: Dict[str, int] = {}
    for style in style_list:
        if style.name not in style_by_name:
            style_by_name[style.name] = style
            style_encodings[style.name] = style.encoding

    default_style = style_by_name.get("Default") or (style_list[0] if style_list else None)
    resolved_style = style_by_name.get(style_name) if style_name else default_style

    if resolved_style is not None:
        base_name: Optional[str] = resolved_style.name
        base_encoding = resolved_style.encoding
    elif not style_list:
        base_name = style_name or "Default"
        base_encoding = 1
    else:
        # Entry references an undefined style while other styles exist.
        base_name = None
        base_encoding = -1

    _needs_fix, affected = _analyze_rtl_inline_styles(
        text,
        base_name,
        base_encoding,
        style_encodings,
        include_punctuation=include_punctuation,
    )
    return affected

# Per-document entry validation cache keyed by id(doc) -> (weakref, entry_cache).
# SubtitleDocument is an unhashable dataclass, so weakref + finalize is used
# instead of WeakKeyDictionary; stale entry IDs are pruned on every pass.
# Protected by _CACHE_LOCK so background validation and main-thread calls
# never race on cache slot lookup/swap/cleanup.
_DOC_VALIDATION_CACHE: Dict[int, Tuple[weakref.ref, Dict[int, tuple]]] = {}
_CACHE_LOCK = threading.Lock()


def _get_doc_cache(
    doc: SubtitleDocument,
) -> Optional[Tuple[int, weakref.ref, Dict[int, tuple]]]:
    doc_id = id(doc)
    with _CACHE_LOCK:
        cached = _DOC_VALIDATION_CACHE.get(doc_id)
        if cached is not None and cached[0]() is doc:
            return doc_id, cached[0], cached[1]
        try:
            ref = weakref.ref(doc)
        except TypeError:
            return None
        entry_cache: Dict[int, tuple] = {}
        _DOC_VALIDATION_CACHE[doc_id] = (ref, entry_cache)

    def _cleanup(_ref=ref, _doc_id=doc_id):
        with _CACHE_LOCK:
            cur = _DOC_VALIDATION_CACHE.get(_doc_id)
            if cur is not None and cur[0] is _ref:
                _DOC_VALIDATION_CACHE.pop(_doc_id, None)

    weakref.finalize(doc, _cleanup)
    return doc_id, ref, entry_cache


def _first_arg(rest: str) -> Optional[str]:
    """Return the first argument of a tag's trailing text, or None if absent."""
    if not rest:
        return None
    if rest[0] == "(":
        close = rest.rfind(")")
        if close != -1:
            arg_str = rest[1:close]
            if not arg_str.strip():
                return None
            comma = arg_str.find(",")
            return arg_str[:comma].strip() if comma != -1 else arg_str.strip()
    return rest


def _all_args(rest: str) -> List[str]:
    """Return the full argument list of a tag's trailing text."""
    if not rest:
        return []
    if rest[0] == "(":
        close = rest.rfind(")")
        if close != -1:
            arg_str = rest[1:close]
            if not arg_str.strip():
                return []
            if "," not in arg_str:
                return [arg_str.strip()]
            return [a.strip() for a in arg_str.split(",")]
    return [rest]


def _apply_fallback_tags(
    tags,
    state: list,
    res_w: Optional[int],
    res_h: Optional[int],
    *,
    inside_t: bool = False,
    block_index: Optional[int] = None,
) -> None:
    """Fold parsed OverrideTag items into mutable validator accumulator ``state``.

    ``state`` layout:
    [first_nonzero_fsp, has_pos, has_move, an_count, a_count,
     contradictory_bold, excessive_blurs, renderer_set, pos_resolved, pos_oob_xy,
     uses_coords, invalid_inline_colors, bold_by_block]
    """
    renderer_tags = RENDERER_DEPENDENT_TAGS
    validator_names = _VALIDATOR_TAG_NAMES
    coord_tags = _COORD_TAG_NAMES
    color_tags = _INLINE_COLOR_TAG_NAMES
    for tag in tags:
        name = tag.name
        if name in coord_tags:
            state[10] = True
        if name not in validator_names:
            continue
        if name == "t":
            rset = state[7]
            if rset is None:
                state[7] = {"t"}
            else:
                rset.add("t")
            children = tag.children
            if children is None and tag.args:
                raw_seg = tag.raw[1:] if tag.raw.startswith("\\") else tag.raw
                parsed_t = parse_tag_segment(raw_seg, tag.block_index, recursive=True)
                children = parsed_t.children if parsed_t is not None else None
            if children:
                _apply_fallback_tags(
                    children, state, res_w, res_h,
                    inside_t=True, block_index=block_index,
                )
            continue
        if name in renderer_tags:
            rset = state[7]
            if rset is None:
                state[7] = {name}
            else:
                rset.add(name)
            continue
        if name in color_tags:
            if tag.args:
                arg0 = tag.args[0].strip()
                if arg0 and not is_valid_ass_color(arg0):
                    colors = state[11]
                    if colors is None:
                        state[11] = [(name, arg0)]
                    else:
                        colors.append((name, arg0))
            continue
        if name == "pos":
            if not inside_t:
                state[1] = True
            if not state[8] and len(tag.args) >= 2:
                try:
                    x = float(tag.args[0])
                    y = float(tag.args[1])
                except ValueError:
                    continue
                state[8] = True
                if x < 0 or y < 0 or x > res_w or y > res_h:
                    state[9] = (x, y)
        elif name == "move":
            if not inside_t:
                state[2] = True
            if not state[8] and len(tag.args) >= 4:
                try:
                    x1 = float(tag.args[0])
                    y1 = float(tag.args[1])
                    x2 = float(tag.args[2])
                    y2 = float(tag.args[3])
                    if len(tag.args) >= 5:
                        float(tag.args[4])
                    if len(tag.args) >= 6:
                        float(tag.args[5])
                except ValueError:
                    continue
                state[8] = True
                if x1 < 0 or y1 < 0 or x1 > res_w or y1 > res_h:
                    state[9] = (x1, y1)
                elif x2 < 0 or y2 < 0 or x2 > res_w or y2 > res_h:
                    state[9] = (x2, y2)
        elif name == "an":
            if not inside_t:
                state[3] += 1
        elif name == "a":
            if not inside_t:
                state[4] += 1
        elif name == "b":
            if not inside_t and tag.args and tag.args[0].strip():
                b_idx = tag.block_index if block_index is None else block_index
                b_counts = state[12]
                cnt = b_counts.get(b_idx, 0) + 1
                b_counts[b_idx] = cnt
                if cnt > 1:
                    state[5] = True
        elif name == "blur":
            if tag.args:
                try:
                    arg = float(tag.args[0])
                except ValueError:
                    continue
                if arg > BLUR_MAX_WARN:
                    blurs = state[6]
                    if blurs is None:
                        state[6] = [arg]
                    else:
                        blurs.append(arg)
        elif name == "fsp":
            if state[0] is None and tag.args and _is_nonzero_fsp(tag.args[0]):
                state[0] = tag.args[0]


def _validate_entry(
    idx: int,
    text: str,
    style_name: Optional[str],
    spacing_str: str,
    res_w: Optional[int],
    res_h: Optional[int],
    style_defined: bool = True,
    inverted_timing: bool = False,
    resolved_encoding: int = -1,
    rtl_encoding_styles: frozenset = frozenset(),
) -> Tuple[
    Tuple[CompatIssue, ...],
    Optional[CompatIssue],
    Tuple[CompatIssue, ...],
    Optional[CompatIssue],
    bool,
    bool,
]:
    """Run all per-entry ASS compatibility checks in a single pass."""

    first_nonzero_fsp: Optional[str] = None
    has_pos = False
    has_move = False
    an_count = 0
    a_count = 0
    contradictory_bold = False
    has_t = False
    excessive_blurs: Optional[List[float]] = None
    renderer_set: Optional[set] = None
    valid_res = res_w is not None and res_h is not None and res_w > 0 and res_h > 0
    pos_resolved = not valid_res
    pos_oob_xy: Optional[Tuple[float, float]] = None
    uses_coords = False
    invalid_inline_colors: Optional[List[Tuple[str, str]]] = None

    # 1. Single-pass brace-balance check + block extraction.
    find = text.find
    o = find("{")
    c = find("}")
    blocks = None
    use_fallback_extract = False
    if o == -1:
        unbalanced = c != -1
    elif c == -1 or c < o:
        unbalanced = True
        use_fallback_extract = True
    else:
        o2 = find("{", o + 1)
        if o2 == -1:
            if find("}", c + 1) == -1:
                unbalanced = False
                blocks = (text[o + 1:c],)
            else:
                unbalanced = True
                use_fallback_extract = True
        else:
            block_list: List[str] = []
            pos_o = o
            pos_c = c
            nested_or_bad = False
            while True:
                if pos_c == -1 or pos_c < pos_o:
                    nested_or_bad = True
                    break
                next_o = find("{", pos_o + 1)
                if next_o != -1 and next_o < pos_c:
                    nested_or_bad = True
                    break
                block_list.append(text[pos_o + 1:pos_c])
                next_c = find("}", pos_c + 1)
                if next_o == -1:
                    if next_c != -1:
                        nested_or_bad = True
                    break
                pos_o = next_o
                pos_c = next_c
            if nested_or_bad:
                unbalanced = has_unbalanced_braces(text)
                use_fallback_extract = True
            else:
                unbalanced = False
                blocks = block_list

    # 2. Extract validator-relevant tag facts in a single pass.
    if use_fallback_extract:
        bold_by_block: Dict[int, int] = {}
        state = [
            first_nonzero_fsp, has_pos, has_move, an_count, a_count,
            contradictory_bold, excessive_blurs, renderer_set,
            pos_resolved, pos_oob_xy, uses_coords, invalid_inline_colors,
            bold_by_block,
        ]
        _apply_fallback_tags(
            extract_override_tags(text, recursive=False), state, res_w, res_h
        )
        (
            first_nonzero_fsp, has_pos, has_move, an_count, a_count,
            contradictory_bold, excessive_blurs, renderer_set,
            pos_resolved, pos_oob_xy, uses_coords, invalid_inline_colors,
            _bold_by_block,
        ) = state
    elif blocks is not None:
        first_upper = _VALIDATOR_FIRST_UPPER
        validator_names = _VALIDATOR_TAG_NAMES
        advance_depth = _advance_paren_depth
        first_arg_fn = _first_arg
        all_args_fn = _all_args
        bold_by_block = {}

        for block_idx, body in enumerate(blocks):
            if "\\" not in body:
                continue
            if "\n" in body:
                state = [
                    first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                    contradictory_bold, excessive_blurs, renderer_set,
                    pos_resolved, pos_oob_xy, uses_coords, invalid_inline_colors,
                    bold_by_block,
                ]
                _apply_fallback_tags(
                    parse_override_block(body, recursive=True),
                    state, res_w, res_h,
                    block_index=block_idx,
                )
                (
                    first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                    contradictory_bold, excessive_blurs, renderer_set,
                    pos_resolved, pos_oob_xy, uses_coords, invalid_inline_colors,
                    bold_by_block,
                ) = state
                continue

            parts = body.split("\\")
            has_parens = "(" in body
            if has_parens:
                p0_text = parts[0]
                depth = advance_depth(p0_text, 0) if "(" in p0_text else 0
            else:
                depth = 0
            merge_start = -1
            n_parts = len(parts)
            i = 1
            while i < n_parts:
                part = parts[i]
                if not has_parens:
                    seg = part
                    i += 1
                    if not seg:
                        continue
                elif depth == 0:
                    if "(" not in part:
                        seg = part
                        i += 1
                        if not seg:
                            continue
                    else:
                        if ")" not in part:
                            depth = part.count("(")
                        elif part[-1] == ")" and part.count("(") == 1 and part.count(")") == 1:
                            depth = 0
                        else:
                            depth = advance_depth(part, 0)
                        if depth == 0:
                            seg = part
                            i += 1
                            if not seg:
                                continue
                        else:
                            # Multi-part paren segment (almost always \t(...)).
                            p0 = part[0]
                            if p0 == "t":
                                has_t = True
                                merge_start = i
                            elif p0 == "i" and part.startswith("iclip"):
                                uses_coords = True
                                if renderer_set is None:
                                    renderer_set = {"iclip"}
                                else:
                                    renderer_set.add("iclip")
                            elif p0 == "c" and part.startswith("clip"):
                                uses_coords = True
                            else:
                                merge_start = i
                            i += 1
                            continue
                else:
                    # Inside parentheses (depth > 0).
                    if "(" not in part:
                        if ")" in part:
                            if depth == 1:
                                depth = 0
                            else:
                                depth -= part.count(")")
                                if depth < 0:
                                    depth = 0
                    else:
                        depth = advance_depth(part, depth)
                    if depth == 0 and merge_start != -1:
                        seg = "\\".join(parts[merge_start:i + 1])
                        merge_start = -1
                        i += 1
                    else:
                        i += 1
                        continue

                # Inline classification of a single top-level tag segment `seg`.
                c0 = seg[0]
                if c0 == "t" and (len(seg) == 1 or seg[1] == "("):
                    has_t = True
                    t_tag = parse_tag_segment(seg, block_idx, recursive=True)
                    if t_tag is not None and t_tag.children:
                        state = [
                            first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                            contradictory_bold, excessive_blurs, renderer_set,
                            pos_resolved, pos_oob_xy, uses_coords, invalid_inline_colors,
                            bold_by_block,
                        ]
                        _apply_fallback_tags(
                            t_tag.children, state, res_w, res_h,
                            inside_t=True, block_index=block_idx,
                        )
                        (
                            first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                            contradictory_bold, excessive_blurs, renderer_set,
                            pos_resolved, pos_oob_xy, uses_coords, invalid_inline_colors,
                            bold_by_block,
                        ) = state
                    continue
                if c0 == "p":
                    if seg.startswith("pos"):
                        has_pos = True
                        uses_coords = True
                        if not pos_resolved:
                            args = all_args_fn(seg[3:])
                            if len(args) >= 2:
                                try:
                                    x = float(args[0])
                                    y = float(args[1])
                                except ValueError:
                                    continue
                                pos_resolved = True
                                if x < 0 or y < 0 or x > res_w or y > res_h:
                                    pos_oob_xy = (x, y)
                    elif seg.startswith("pbo"):
                        if renderer_set is None:
                            renderer_set = {"pbo"}
                        else:
                            renderer_set.add("pbo")
                    else:
                        if renderer_set is None:
                            renderer_set = {"p"}
                        else:
                            renderer_set.add("p")
                    continue
                if c0 == "c":
                    if seg.startswith("clip") or seg[:4].lower() == "clip":
                        uses_coords = True
                    else:
                        arg0 = first_arg_fn(seg[1:])
                        if arg0 is not None and arg0.strip() and not is_valid_ass_color(arg0):
                            if invalid_inline_colors is None:
                                invalid_inline_colors = [("c", arg0.strip())]
                            else:
                                invalid_inline_colors.append(("c", arg0.strip()))
                    continue
                if c0 in ("1", "2", "3", "4") and len(seg) >= 2 and seg[1] in ("c", "C"):
                    arg0 = first_arg_fn(seg[2:])
                    if arg0 is not None and arg0.strip() and not is_valid_ass_color(arg0):
                        if invalid_inline_colors is None:
                            invalid_inline_colors = [(seg[:2].lower(), arg0.strip())]
                        else:
                            invalid_inline_colors.append((seg[:2].lower(), arg0.strip()))
                    continue
                if c0 == "f":
                    c1 = seg[1:2]
                    if c1 == "n" or c1 == "e":
                        continue
                    if c1 == "s":
                        if seg.startswith("fscx"):
                            if renderer_set is None:
                                renderer_set = {"fscx"}
                            else:
                                renderer_set.add("fscx")
                        elif seg.startswith("fscy"):
                            if renderer_set is None:
                                renderer_set = {"fscy"}
                            else:
                                renderer_set.add("fscy")
                        elif seg.startswith("fsp"):
                            if first_nonzero_fsp is None:
                                arg0 = first_arg_fn(seg[3:])
                                if _is_nonzero_fsp(arg0):
                                    first_nonzero_fsp = arg0
                        continue
                    if c1 == "r":
                        p3 = seg[:3]
                        rname = p3 if (p3 == "frx" or p3 == "fry" or p3 == "frz") else "fr"
                        if renderer_set is None:
                            renderer_set = {rname}
                        else:
                            renderer_set.add(rname)
                        continue
                    if c1 == "a":
                        p3 = seg[:3]
                        if p3 == "fax" or p3 == "fay":
                            if renderer_set is None:
                                renderer_set = {p3}
                            else:
                                renderer_set.add(p3)
                            continue
                    if seg[:5].islower():
                        continue
                elif c0 == "a":
                    if seg.startswith("an"):
                        an_count += 1
                    elif seg.startswith("alpha"):
                        pass
                    else:
                        a_count += 1
                    continue
                elif c0 == "b":
                    if seg.startswith("blur"):
                        arg0 = first_arg_fn(seg[4:])
                        if arg0 is not None:
                            try:
                                arg = float(arg0)
                            except ValueError:
                                continue
                            if arg > BLUR_MAX_WARN:
                                if excessive_blurs is None:
                                    excessive_blurs = [arg]
                                else:
                                    excessive_blurs.append(arg)
                    elif seg.startswith("bord") or seg.startswith("be"):
                        pass
                    else:
                        arg0 = first_arg_fn(seg[1:])
                        if arg0 is not None and arg0.strip():
                            cnt = bold_by_block.get(block_idx, 0) + 1
                            bold_by_block[block_idx] = cnt
                            if cnt > 1:
                                contradictory_bold = True
                    continue
                elif c0 == "i":
                    if seg.startswith("iclip"):
                        uses_coords = True
                        if renderer_set is None:
                            renderer_set = {"iclip"}
                        else:
                            renderer_set.add("iclip")
                    continue
                elif c0 == "m":
                    if seg.startswith("move"):
                        has_move = True
                        uses_coords = True
                        if not pos_resolved:
                            args = all_args_fn(seg[4:])
                            if len(args) >= 4:
                                try:
                                    x1 = float(args[0])
                                    y1 = float(args[1])
                                    x2 = float(args[2])
                                    y2 = float(args[3])
                                    if len(args) >= 5:
                                        float(args[4])
                                    if len(args) >= 6:
                                        float(args[5])
                                except ValueError:
                                    continue
                                pos_resolved = True
                                if x1 < 0 or y1 < 0 or x1 > res_w or y1 > res_h:
                                    pos_oob_xy = (x1, y1)
                                elif x2 < 0 or y2 < 0 or x2 > res_w or y2 > res_h:
                                    pos_oob_xy = (x2, y2)
                        continue
                    if seg[:5].islower():
                        continue
                elif c0 == "o":
                    if seg.startswith("org"):
                        uses_coords = True
                        if renderer_set is None:
                            renderer_set = {"org"}
                        else:
                            renderer_set.add("org")
                        continue
                    if seg[:5].islower():
                        continue
                elif c0 not in first_upper:
                    continue

                # Rare mixed-case / uppercase validator tag fallback.
                tag = parse_tag_segment(seg, block_idx, recursive=True)
                if tag is not None and tag.name in validator_names:
                    state = [
                        first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                        contradictory_bold, excessive_blurs, renderer_set,
                        pos_resolved, pos_oob_xy, uses_coords, invalid_inline_colors,
                        bold_by_block,
                    ]
                    _apply_fallback_tags(
                        (tag,),
                        state, res_w, res_h,
                        block_index=block_idx,
                    )
                    (
                        first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                        contradictory_bold, excessive_blurs, renderer_set,
                        pos_resolved, pos_oob_xy, uses_coords, invalid_inline_colors,
                        bold_by_block,
                    ) = state

            if merge_start != -1:
                # Unclosed parenthesis at end of block; delegate to full parser.
                seg_tail = "\\".join(parts[merge_start:])
                state = [
                    first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                    contradictory_bold, excessive_blurs, renderer_set,
                    pos_resolved, pos_oob_xy, uses_coords, invalid_inline_colors,
                    bold_by_block,
                ]
                _apply_fallback_tags(
                    parse_override_block("\\" + seg_tail, recursive=True),
                    state, res_w, res_h,
                    block_index=block_idx,
                )
                (
                    first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                    contradictory_bold, excessive_blurs, renderer_set,
                    pos_resolved, pos_oob_xy, uses_coords, invalid_inline_colors,
                    bold_by_block,
                ) = state

    if has_t:
        if renderer_set is None:
            renderer_set = {"t"}
        else:
            renderer_set.add("t")

    # 3. Materialize the per-entry issue buckets.
    is_ascii = text.isascii()
    location = f"Dialogue entry {idx}"

    # Bucket 1: Arabic spacing
    arabic_tuple: Tuple[CompatIssue, ...] = ()
    if not is_ascii and (spacing_str or first_nonzero_fsp is not None) and ARABIC_RE.search(text):
        arabic_list: List[CompatIssue] = []
        if spacing_str:
            arabic_list.append(_spacing_issue_fields(idx, style_name, spacing_str))
        if first_nonzero_fsp is not None:
            arabic_list.append(_spacing_issue_fields(idx, style_name, f"\\fsp {first_nonzero_fsp}"))
        arabic_tuple = tuple(arabic_list)

    # Bucket 2: Emoji
    emoji_issue: Optional[CompatIssue] = None
    if not is_ascii and EMOJI_RE.search(text):
        emoji_issue = CompatIssue(
            severity=CompatSeverity.INFO,
            code="text.emoji",
            message=(
                f"Dialogue entry {idx}: contains emoji, which may "
                f"render inconsistently without an emoji-capable font"
            ),
            location=location,
            entry_index=idx,
        )

    # Bucket 3: Override tags + entry-level metadata/timing/color issues
    tag_issues_list: Optional[List[CompatIssue]] = None
    if (
        unbalanced
        or (has_pos and has_move)
        or an_count > 1
        or a_count > 1
        or contradictory_bold
        or excessive_blurs is not None
        or renderer_set is not None
        or invalid_inline_colors is not None
        or not style_defined
        or inverted_timing
    ):
        tag_issues_list = []
        if inverted_timing:
            tag_issues_list.append(CompatIssue(
                severity=CompatSeverity.ERROR,
                code="timing.inverted",
                message=f"Dialogue entry {idx}: end time precedes start time",
                location=location,
                entry_index=idx,
            ))
        if not style_defined:
            tag_issues_list.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="style.undefined",
                message=f"Dialogue entry {idx}: references undefined style '{style_name}'",
                location=location,
                entry_index=idx,
            ))
        if unbalanced:
            tag_issues_list.append(CompatIssue(
                severity=CompatSeverity.ERROR,
                code="tags.unbalanced_braces",
                message=(
                    f"Dialogue entry {idx}: unbalanced {{ }} in "
                    f"override tags"
                ),
                location=location,
                entry_index=idx,
            ))
        if has_pos and has_move:
            tag_issues_list.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="tags.pos_move_conflict",
                message=(
                    f"Dialogue entry {idx}: mixes \\pos and \\move "
                    f"(use one)"
                ),
                location=location,
                entry_index=idx,
            ))
        if an_count > 1 or a_count > 1:
            tag_issues_list.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="tags.duplicate_position",
                message=(
                    f"Dialogue entry {idx}: duplicate alignment tag"
                ),
                location=location,
                entry_index=idx,
            ))
        if contradictory_bold:
            tag_issues_list.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="tags.contradictory_bold",
                message=(
                    f"Dialogue entry {idx}: contradictory \\b1 and \\b0"
                ),
                location=location,
                entry_index=idx,
            ))
        if excessive_blurs is not None:
            for arg in excessive_blurs:
                tag_issues_list.append(CompatIssue(
                    severity=CompatSeverity.WARNING,
                    code="tags.excessive_blur",
                    message=(
                        f"Dialogue entry {idx}: \\blur value {arg} "
                        f"is extremely large"
                    ),
                    location=location,
                    fix={"kind": "blur", "entry_index": idx},
                    entry_index=idx,
                ))
        if invalid_inline_colors is not None:
            for tag_name, color_val in invalid_inline_colors:
                tag_issues_list.append(CompatIssue(
                    severity=CompatSeverity.WARNING,
                    code="color.inline_invalid",
                    message=(
                        f"Dialogue entry {idx}: inline \\{tag_name} color "
                        f"'{color_val}' is not a valid ASS color (&H[A]BBGGRR)"
                    ),
                    location=location,
                    entry_index=idx,
                ))
        if renderer_set is not None:
            renderer_names = sorted(renderer_set)
            tag_issues_list.append(CompatIssue(
                severity=CompatSeverity.INFO,
                code="tags.renderer_dependent",
                message=(
                    f"Dialogue entry {idx}: uses renderer-dependent "
                    f"tag(s): {renderer_names} (may render differently across "
                    f"players)"
                ),
                location=location,
                entry_index=idx,
            ))
    tag_tuple: Tuple[CompatIssue, ...] = tuple(tag_issues_list) if tag_issues_list else ()

    # Bucket 4: Position bounds
    pos_issue: Optional[CompatIssue] = None
    if pos_oob_xy is not None:
        x, y = pos_oob_xy
        pos_issue = CompatIssue(
            severity=CompatSeverity.WARNING,
            code="position.out_of_bounds",
            message=(
                f"Dialogue entry {idx}: \\pos ({x},{y}) is outside "
                f"the script resolution ({res_w}x{res_h})"
            ),
            location=location,
            entry_index=idx,
        )

    rtl_inline_issue = _entry_needs_rtl_encoding(
        text, resolved_encoding, rtl_encoding_styles
    )

    return arabic_tuple, emoji_issue, tag_tuple, pos_issue, uses_coords, rtl_inline_issue


def validate_srt_document(doc: SubtitleDocument) -> List[CompatIssue]:
    """Validate an SRT or WebVTT document for stray ASS tags, inverted timings, and broken HTML."""
    issues: List[CompatIssue] = []
    is_vtt = doc.format == SubtitleFormat.VTT
    for entry in doc.entries:
        idx = entry.index
        location = f"Subtitle {idx}"
        if entry.end_time.total_milliseconds < entry.start_time.total_milliseconds:
            issues.append(CompatIssue(
                severity=CompatSeverity.ERROR,
                code="timing.inverted",
                message=f"Subtitle {idx}: end time precedes start time",
                location=location,
                entry_index=idx,
            ))
        text = entry.text or ""
        if "{" in text and _STRAY_ASS_BLOCK_RE.search(text):
            issues.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="srt.stray_ass_tags",
                message=f"Subtitle {idx}: contains stray ASS override tags",
                location=location,
                entry_index=idx,
            ))
        if "<" in text:
            stack: List[str] = []
            unbalanced = False
            for m in _SRT_TAG_TOKEN_RE.finditer(text):
                raw = m.group(0)
                tag_name = m.group(1).split(".", 1)[0].lower()
                if SRT_BREAK_RE.fullmatch(raw) or raw.endswith("/>"):
                    continue
                if tag_name not in SRT_CONTAINER_TAGS:
                    continue
                if raw.startswith("</"):
                    if is_vtt and tag_name != "v":
                        while stack and stack[-1] == "v":
                            stack.pop()
                    if not stack or stack[-1] != tag_name:
                        unbalanced = True
                        break
                    stack.pop()
                else:
                    stack.append(tag_name)
            remaining = [t for t in stack if t != "v"] if is_vtt else stack
            if unbalanced or remaining:
                issues.append(CompatIssue(
                    severity=CompatSeverity.WARNING,
                    code="srt.unbalanced_tags",
                    message=f"Subtitle {idx}: unbalanced HTML formatting tags",
                    location=location,
                    entry_index=idx,
                ))
    return issues


def validate_document(
    doc: SubtitleDocument,
    installed_fonts: Optional[Iterable[str]] = None,
    *,
    cache_key: Optional[SubtitleDocument] = None,
) -> List[CompatIssue]:
    """Run all compatibility checks on a subtitle document and return issues.

    Dispatches SRT/VTT documents to :func:`validate_srt_document` and ASS/SSA
    documents to the full ASS single-pass validator.

    ``cache_key`` may be passed when validating a shallow snapshot of a live
    document (e.g. from a background thread) so the live document's per-entry
    cache is reused and warmed safely.
    """
    if doc.format in (SubtitleFormat.SRT, SubtitleFormat.VTT):
        return validate_srt_document(doc)

    issues: List[CompatIssue] = []
    is_ssa = doc.format == SubtitleFormat.SSA
    # Build O(1) style lookups (first-wins, matching get_style_by_name).
    style_spacing: Dict[str, str] = {}
    style_by_name: Dict[str, ASSStyle] = {}
    style_names: set[str] = set()
    rtl_encoding_styles_set: set[str] = set()
    for style in doc.styles:
        issues.extend(_check_colors(style, is_ssa=is_ssa))
        issues.extend(_check_scales(style))
        style_names.add(style.name)
        if style.name not in style_by_name:
            style_by_name[style.name] = style
            style_spacing[style.name] = str(style.spacing) if style.spacing != 0 else ""
            if style.encoding == -1:
                rtl_encoding_styles_set.add(style.name)
    rtl_encoding_styles = frozenset(rtl_encoding_styles_set)
    default_style = style_by_name.get("Default") or (doc.styles[0] if doc.styles else None)

    if installed_fonts is not None:
        issues.extend(_check_fonts(doc, installed_fonts))

    # Parse PlayResX / PlayResY once for position-bounds checks.
    try:
        res_w: Optional[int] = int(float(doc.metadata.get("PlayResX", "")))
        res_h: Optional[int] = int(float(doc.metadata.get("PlayResY", "")))
    except (ValueError, TypeError):
        res_w = None
        res_h = None

    cache_target = doc if cache_key is None else cache_key
    cache_info = _get_doc_cache(cache_target)
    old_cache = cache_info[2] if cache_info is not None else None
    new_cache: Optional[Dict[int, tuple]] = {} if cache_info is not None else None

    arabic_issues: List[CompatIssue] = []
    rtl_inline_by_style: Dict[str, Tuple[int, int]] = {}
    emoji_issues: List[CompatIssue] = []
    tag_issues: List[CompatIssue] = []
    pos_issues: List[CompatIssue] = []
    any_uses_coords = False

    spacing_get = style_spacing.get
    style_get = style_by_name.get
    arabic_extend = arabic_issues.extend
    emoji_append = emoji_issues.append
    tag_extend = tag_issues.extend
    pos_append = pos_issues.append

    if old_cache is not None and new_cache is not None:
        old_get = old_cache.get
        for entry in doc.entries:
            if entry.is_comment:
                continue
            eid = id(entry)
            idx = entry.index
            text = entry.text
            style_name = entry.style
            spacing_str = spacing_get(style_name, "")
            style_defined = (not style_name) or (style_name in style_names)
            inverted_timing = (
                entry.end_time.total_milliseconds < entry.start_time.total_milliseconds
            )
            resolved_style = style_get(style_name) if style_name else default_style
            resolved_encoding = (
                resolved_style.encoding
                if resolved_style is not None
                else (1 if not doc.styles else -1)
            )
            reset_enc_key = (
                rtl_encoding_styles if ("\\r" in text or "\\R" in text) else None
            )
            key = (
                idx, text, style_name, spacing_str, res_w, res_h,
                style_defined, inverted_timing,
                resolved_encoding == -1, reset_enc_key,
            )
            hit = old_get(eid)
            if hit is not None and hit[0] == key:
                arabic_t, emoji_iss, tag_t, pos_iss, entry_coords, rtl_inline = hit[1]
                new_cache[eid] = hit
            else:
                res = _validate_entry(
                    idx, text, style_name, spacing_str, res_w, res_h,
                    style_defined=style_defined,
                    inverted_timing=inverted_timing,
                    resolved_encoding=resolved_encoding,
                    rtl_encoding_styles=rtl_encoding_styles,
                )
                arabic_t, emoji_iss, tag_t, pos_iss, entry_coords, rtl_inline = res
                new_cache[eid] = (key, res)
            any_uses_coords |= entry_coords
            if arabic_t:
                arabic_extend(arabic_t)
            if rtl_inline and (resolved_style is not None or not doc.styles):
                sname = (
                    resolved_style.name
                    if resolved_style is not None
                    else (style_name or "Default")
                )
                prev = rtl_inline_by_style.get(sname)
                if prev is None:
                    rtl_inline_by_style[sname] = (idx, 1)
                else:
                    rtl_inline_by_style[sname] = (prev[0], prev[1] + 1)
            if emoji_iss is not None:
                emoji_append(emoji_iss)
            if tag_t:
                tag_extend(tag_t)
            if pos_iss is not None:
                pos_append(pos_iss)
        # Replace cache dict so deleted/replaced entries are automatically pruned.
        doc_id, doc_ref, _ = cache_info
        with _CACHE_LOCK:
            cur = _DOC_VALIDATION_CACHE.get(doc_id)
            if cur is not None and cur[0] is doc_ref:
                _DOC_VALIDATION_CACHE[doc_id] = (doc_ref, new_cache)
    else:
        for entry in doc.entries:
            if entry.is_comment:
                continue
            idx = entry.index
            text = entry.text
            style_name = entry.style
            spacing_str = spacing_get(style_name, "")
            style_defined = (not style_name) or (style_name in style_names)
            inverted_timing = (
                entry.end_time.total_milliseconds < entry.start_time.total_milliseconds
            )
            resolved_style = style_get(style_name) if style_name else default_style
            resolved_encoding = (
                resolved_style.encoding
                if resolved_style is not None
                else (1 if not doc.styles else -1)
            )
            (
                arabic_t, emoji_iss, tag_t, pos_iss, entry_coords, rtl_inline,
            ) = _validate_entry(
                idx, text, style_name, spacing_str, res_w, res_h,
                style_defined=style_defined,
                inverted_timing=inverted_timing,
                resolved_encoding=resolved_encoding,
                rtl_encoding_styles=rtl_encoding_styles,
            )
            any_uses_coords |= entry_coords
            if arabic_t:
                arabic_extend(arabic_t)
            if rtl_inline and (resolved_style is not None or not doc.styles):
                sname = (
                    resolved_style.name
                    if resolved_style is not None
                    else (style_name or "Default")
                )
                prev = rtl_inline_by_style.get(sname)
                if prev is None:
                    rtl_inline_by_style[sname] = (idx, 1)
                else:
                    rtl_inline_by_style[sname] = (prev[0], prev[1] + 1)
            if emoji_iss is not None:
                emoji_append(emoji_iss)
            if tag_t:
                tag_extend(tag_t)
            if pos_iss is not None:
                pos_append(pos_iss)

    if any_uses_coords and (res_w is None or res_h is None or res_w <= 0 or res_h <= 0):
        issues.append(CompatIssue(
            severity=CompatSeverity.WARNING,
            code="metadata.playres_missing",
            message=(
                "Script Info is missing valid PlayResX/PlayResY while entries "
                "use positioning or coordinate tags"
            ),
            location="Script Info",
            suggestion="Set PlayResX and PlayResY in Script Info",
        ))

    rtl_encoding_issues: List[CompatIssue] = []
    for sname, (first_idx, count) in rtl_inline_by_style.items():
        detail = (
            f"Dialogue entry {first_idx}"
            if count == 1
            else f"Dialogue entry {first_idx} and {count - 1} more"
        )
        rtl_encoding_issues.append(CompatIssue(
            severity=CompatSeverity.WARNING,
            code="text.rtl_inline_encoding",
            message=(
                f"Style '{sname}' ({detail}): inline formatting on RTL text "
                f"reverses word order in libass/mpv unless Encoding is set "
                f"to -1 (Unicode / Auto BiDi)"
            ),
            location=f"Style '{sname}'",
            suggestion="Set Encoding to -1 (Unicode / Auto BiDi) for this style",
            fix={"kind": "encoding", "style": sname, "encoding": -1},
            entry_index=first_idx,
        ))

    # Preserve exact category ordering: styles -> fonts -> metadata -> arabic -> rtl_encoding -> emoji -> tags -> position.
    issues.extend(arabic_issues)
    issues.extend(rtl_encoding_issues)
    issues.extend(emoji_issues)
    issues.extend(tag_issues)
    issues.extend(pos_issues)
    return issues


def _check_colors(style: ASSStyle, *, is_ssa: bool = False) -> List[CompatIssue]:
    issues: List[CompatIssue] = []
    fields = (
        (style.primary_color, "PrimaryColour"),
        (style.secondary_color, "SecondaryColour"),
        (style.outline_color, "OutlineColour"),
        (style.back_color, "BackColour"),
    )
    for value, field_name in fields:
        parsed = parse_ass_color(value)
        if parsed is None and is_ssa:
            parsed = _parse_ssa_decimal_color(value)
        if parsed is None:
            issues.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="color.unknown_format",
                message=(
                    f"Style '{style.name}': {field_name} '{value}' is not a "
                    f"valid ASS color (&H[A]BBGGRR)"
                ),
                location=f"Style '{style.name}'",
                suggestion="Replace with a valid &H[A]BBGGRR color",
                fix={"kind": "color", "field": COLOR_FIELD_ATTR[field_name],
                     "style": style.name},
            ))
        elif field_name == "PrimaryColour" and parsed[3] == 255:
            issues.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="color.invisible_text",
                message=(
                    f"Style '{style.name}': PrimaryColour is fully transparent "
                    f"(invisible text)"
                ),
                location=f"Style '{style.name}'",
                suggestion="Set alpha to &H00 for opaque text",
                fix={"kind": "color", "field": "primary_color", "alpha": 0,
                     "style": style.name},
            ))
    return issues


def _check_fonts(
    doc: SubtitleDocument,
    installed_fonts: Iterable[str],
) -> List[CompatIssue]:
    # Font family matching is case-insensitive in renderers (and Pango),
    # so "arial" must not be reported missing when "Arial" is installed.
    installed = {f.casefold() for f in installed_fonts}
    issues: List[CompatIssue] = []
    for style in doc.styles:
        if style.fontname.casefold() not in installed:
            issues.append(CompatIssue(
                severity=CompatSeverity.INFO,
                code="font.missing",
                message=(
                    f"Style '{style.name}': font '{style.fontname}' is not "
                    f"installed on this system"
                ),
                location=f"Style '{style.name}'",
            ))
    return issues


def _check_scales(style: ASSStyle) -> List[CompatIssue]:
    issues: List[CompatIssue] = []
    for which, value in (("ScaleX", style.scale_x), ("ScaleY", style.scale_y)):
        if 0 < value < SCALE_MIN_WARN:
            issues.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="style.small_scale",
                message=(
                    f"Style '{style.name}': {which} is extremely small "
                    f"({value}%) and may be invisible"
                ),
                location=f"Style '{style.name}'",
            ))
    return issues


def _spacing_issue_fields(idx: int, style: Optional[str], detail: str) -> CompatIssue:
    """Build a text.arabic_spacing issue from primitive entry fields."""
    return CompatIssue(
        severity=CompatSeverity.WARNING,
        code="text.arabic_spacing",
        message=(
            f"Dialogue entry {idx}: Arabic/cursive text uses "
            f"non-zero letter spacing ({detail}), which breaks joining"
        ),
        location=f"Dialogue entry {idx}",
        suggestion="Set Spacing to 0 for this style",
        fix={"kind": "spacing", "style": style},
        entry_index=idx,
    )
