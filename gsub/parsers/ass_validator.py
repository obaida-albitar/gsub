"""Headless compatibility validator for ASS/SSA subtitle documents.

Pure Python (no GTK/GLib) so it can be unit-tested without a display.
Checks colours, fonts, scales, Arabic spacing, emoji, override tags and
position bounds, returning a list of :class:`CompatIssue`.
"""

import re
import threading
import weakref
from enum import Enum
from dataclasses import dataclass
from typing import Optional, List, Iterable, Dict, Tuple

from gsub.parsers.ass_tags import (
    extract_override_tags,
    parse_override_block,
    has_unbalanced_braces,
    get_positioning,
    RENDERER_DEPENDENT_TAGS,
    _TAG_PATTERN,
    _advance_paren_depth,
)
from gsub.utils import parse_ass_color, is_valid_ass_color, format_ass_color
from gsub.models import SubtitleDocument, ASSStyle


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
_NUM = r"-?[0-9]+(?:\.[0-9]+)?"
_BLUR_RE = re.compile(rf"\\blur(?:\(\s*({_NUM})\s*\)|({_NUM}))")
_FSP_RE = re.compile(rf"\\fsp(?:\([^)]*\)|{_NUM})")


def fix_color(fix: dict, style: ASSStyle) -> str:
    """Compute the replacement color string for a ``color.*`` fix.

    For ``unknown_format`` this returns a safe default for the field; for
    ``invisible_text`` (alpha given) it keeps the RGB but sets alpha to the
    requested value (0 = opaque).
    """
    field = fix["field"]
    if fix.get("alpha") is not None:
        parsed = parse_ass_color(getattr(style, field))
        if parsed is None:
            return DEFAULT_COLORS.get(field, "&H00FFFFFF")
        r, g, b, _ = parsed
        return format_ass_color(r, g, b, fix["alpha"])
    return DEFAULT_COLORS.get(field, "&H00FFFFFF")


def clamp_blur(text: str, max_blur: float = BLUR_MAX_WARN) -> str:
    """Clamp every ``\\blur`` value in ``text`` down to ``max_blur``.

    Handles both the ``\\blur(N)`` and bare ``\\blurN`` spellings; clamped
    values are always rewritten in the canonical ``\\blur(N)`` form.
    """
    def _repl(m: "re.Match") -> str:
        val = float(m.group(1) if m.group(1) is not None else m.group(2))
        if val > max_blur:
            return f"\\blur({max_blur:g})"
        return m.group(0)

    return _BLUR_RE.sub(_repl, text)


def strip_fsp(text: str) -> str:
    """Remove ``\\fsp`` overrides (both ``\\fsp(N)`` and ``\\fspN``) from ``text``."""
    return _FSP_RE.sub("", text)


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


_VALIDATOR_TAG_NAMES = RENDERER_DEPENDENT_TAGS | frozenset({
    "fsp", "pos", "move", "an", "a", "b", "blur",
})
_VALIDATOR_FIRST_UPPER = frozenset(n[0].upper() for n in _VALIDATOR_TAG_NAMES)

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
) -> None:
    """Fold parsed OverrideTag items into mutable validator accumulator ``state``.

    Used only on rare fallback paths (unbalanced/nested braces, newlines in
    blocks, uppercase/mixed-case tag spellings, unclosed parentheses) so the
    common hot path avoids allocating OverrideTag objects.

    ``state`` layout:
    [first_nonzero_fsp, has_pos, has_move, an_count, a_count,
     b_has_1, b_has_0, excessive_blurs, renderer_set, pos_resolved, pos_oob_xy]
    """
    renderer_tags = RENDERER_DEPENDENT_TAGS
    validator_names = _VALIDATOR_TAG_NAMES
    for tag in tags:
        name = tag.name
        if name not in validator_names:
            continue
        if name in renderer_tags:
            rset = state[8]
            if rset is None:
                state[8] = {name}
            else:
                rset.add(name)
        elif name == "pos":
            state[1] = True
            if not state[9] and len(tag.args) >= 2:
                try:
                    x = float(tag.args[0])
                    y = float(tag.args[1])
                except ValueError:
                    continue
                state[9] = True
                if x < 0 or y < 0 or x > res_w or y > res_h:
                    state[10] = (x, y)
        elif name == "move":
            state[2] = True
            if not state[9] and len(tag.args) >= 4:
                try:
                    float(tag.args[0])
                    float(tag.args[1])
                    x2 = float(tag.args[2])
                    y2 = float(tag.args[3])
                    if len(tag.args) >= 5:
                        float(tag.args[4])
                    if len(tag.args) >= 6:
                        float(tag.args[5])
                except ValueError:
                    continue
                state[9] = True
                if x2 < 0 or y2 < 0 or x2 > res_w or y2 > res_h:
                    state[10] = (x2, y2)
        elif name == "an":
            state[3] += 1
            if not state[9] and tag.args:
                try:
                    int(tag.args[0])
                except ValueError:
                    continue
                state[9] = True
        elif name == "a":
            state[4] += 1
            if not state[9] and tag.args:
                try:
                    int(tag.args[0])
                except ValueError:
                    continue
                state[9] = True
        elif name == "b":
            if tag.args:
                arg0 = tag.args[0]
                if arg0 == "1":
                    state[5] = True
                elif arg0 == "0":
                    state[6] = True
        elif name == "blur":
            if tag.args:
                try:
                    arg = float(tag.args[0])
                except ValueError:
                    continue
                if arg > BLUR_MAX_WARN:
                    blurs = state[7]
                    if blurs is None:
                        state[7] = [arg]
                    else:
                        blurs.append(arg)
        elif name == "fsp":
            if state[0] is None and tag.args and tag.args[0] != "0":
                state[0] = tag.args[0]


def _validate_entry(
    idx: int,
    text: str,
    style_name: Optional[str],
    spacing_str: str,
    res_w: Optional[int],
    res_h: Optional[int],
) -> Tuple[Tuple[CompatIssue, ...], Optional[CompatIssue], Tuple[CompatIssue, ...], Optional[CompatIssue]]:
    """Run all 4 per-entry compatibility checks in a single pass."""

    first_nonzero_fsp: Optional[str] = None
    has_pos = False
    has_move = False
    an_count = 0
    a_count = 0
    b_has_1 = False
    b_has_0 = False
    has_t = False
    excessive_blurs: Optional[List[float]] = None
    renderer_set: Optional[set] = None
    pos_resolved = res_w is None
    pos_oob_xy: Optional[Tuple[float, float]] = None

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

    # 2. Extract only validator-relevant tag facts in a single pass.
    if use_fallback_extract:
        state = [
            first_nonzero_fsp, has_pos, has_move, an_count, a_count,
            b_has_1, b_has_0, excessive_blurs, renderer_set,
            pos_resolved, pos_oob_xy,
        ]
        _apply_fallback_tags(extract_override_tags(text), state, res_w, res_h)
        (
            first_nonzero_fsp, has_pos, has_move, an_count, a_count,
            b_has_1, b_has_0, excessive_blurs, renderer_set,
            pos_resolved, pos_oob_xy,
        ) = state
    elif blocks is not None:
        first_upper = _VALIDATOR_FIRST_UPPER
        validator_names = _VALIDATOR_TAG_NAMES
        tag_pattern_match = _TAG_PATTERN.match
        advance_depth = _advance_paren_depth
        first_arg_fn = _first_arg
        all_args_fn = _all_args

        for body in blocks:
            if "\\" not in body:
                continue
            if "\n" in body:
                state = [
                    first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                    b_has_1, b_has_0, excessive_blurs, renderer_set,
                    pos_resolved, pos_oob_xy,
                ]
                _apply_fallback_tags(parse_override_block(body), state, res_w, res_h)
                (
                    first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                    b_has_1, b_has_0, excessive_blurs, renderer_set,
                    pos_resolved, pos_oob_xy,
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
                            # For tags whose args are never inspected, record
                            # them immediately and skip re-joining the parts.
                            p0 = part[0]
                            if p0 == "t":
                                has_t = True
                            elif p0 == "i" and part.startswith("iclip"):
                                if renderer_set is None:
                                    renderer_set = {"iclip"}
                                else:
                                    renderer_set.add("iclip")
                            elif p0 == "c" and part.startswith("clip"):
                                pass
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
                if c0 == "t":
                    has_t = True
                    continue
                if c0 == "p":
                    if seg.startswith("pos"):
                        has_pos = True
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
                                if arg0 is not None and arg0 != "0":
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
                        if not pos_resolved:
                            arg0 = first_arg_fn(seg[2:])
                            if arg0 is not None:
                                try:
                                    int(arg0)
                                except ValueError:
                                    continue
                                pos_resolved = True
                    elif seg.startswith("alpha"):
                        pass
                    else:
                        a_count += 1
                        if not pos_resolved:
                            arg0 = first_arg_fn(seg[1:])
                            if arg0 is not None:
                                try:
                                    int(arg0)
                                except ValueError:
                                    continue
                                pos_resolved = True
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
                        if not (b_has_1 and b_has_0):
                            arg0 = first_arg_fn(seg[1:])
                            if arg0 == "1":
                                b_has_1 = True
                            elif arg0 == "0":
                                b_has_0 = True
                    continue
                elif c0 == "i":
                    if seg.startswith("iclip"):
                        if renderer_set is None:
                            renderer_set = {"iclip"}
                        else:
                            renderer_set.add("iclip")
                    continue
                elif c0 == "m":
                    if seg.startswith("move"):
                        has_move = True
                        if not pos_resolved:
                            args = all_args_fn(seg[4:])
                            if len(args) >= 4:
                                try:
                                    float(args[0])
                                    float(args[1])
                                    x2 = float(args[2])
                                    y2 = float(args[3])
                                    if len(args) >= 5:
                                        float(args[4])
                                    if len(args) >= 6:
                                        float(args[5])
                                except ValueError:
                                    continue
                                pos_resolved = True
                                if x2 < 0 or y2 < 0 or x2 > res_w or y2 > res_h:
                                    pos_oob_xy = (x2, y2)
                        continue
                    if seg[:5].islower():
                        continue
                elif c0 == "o":
                    if seg.startswith("org"):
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
                m = tag_pattern_match(seg)
                if m and m.group(1).lower() in validator_names:
                    state = [
                        first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                        b_has_1, b_has_0, excessive_blurs, renderer_set,
                        pos_resolved, pos_oob_xy,
                    ]
                    _apply_fallback_tags(parse_override_block("\\" + seg), state, res_w, res_h)
                    (
                        first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                        b_has_1, b_has_0, excessive_blurs, renderer_set,
                        pos_resolved, pos_oob_xy,
                    ) = state

            if merge_start != -1:
                # Unclosed parenthesis at end of block; delegate to full parser.
                seg_tail = "\\".join(parts[merge_start:])
                state = [
                    first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                    b_has_1, b_has_0, excessive_blurs, renderer_set,
                    pos_resolved, pos_oob_xy,
                ]
                _apply_fallback_tags(parse_override_block("\\" + seg_tail), state, res_w, res_h)
                (
                    first_nonzero_fsp, has_pos, has_move, an_count, a_count,
                    b_has_1, b_has_0, excessive_blurs, renderer_set,
                    pos_resolved, pos_oob_xy,
                ) = state

    if has_t:
        if renderer_set is None:
            renderer_set = {"t"}
        else:
            renderer_set.add("t")

    # 3. Materialize the 4 per-entry issue buckets.
    is_ascii = text.isascii()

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
            location=f"Dialogue entry {idx}",
        )

    # Bucket 3: Override tags (exact order matching _check_override_tags)
    tag_issues_list: Optional[List[CompatIssue]] = None
    location: Optional[str] = None
    if (
        unbalanced
        or (has_pos and has_move)
        or an_count > 1
        or a_count > 1
        or (b_has_1 and b_has_0)
        or excessive_blurs is not None
        or renderer_set is not None
    ):
        location = f"Dialogue entry {idx}"
        tag_issues_list = []
        if unbalanced:
            tag_issues_list.append(CompatIssue(
                severity=CompatSeverity.ERROR,
                code="tags.unbalanced_braces",
                message=(
                    f"Dialogue entry {idx}: unbalanced {{ }} in "
                    f"override tags"
                ),
                location=location,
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
            ))
        if an_count > 1 or a_count > 1:
            tag_issues_list.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="tags.duplicate_position",
                message=(
                    f"Dialogue entry {idx}: duplicate alignment tag"
                ),
                location=location,
            ))
        if b_has_1 and b_has_0:
            tag_issues_list.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="tags.contradictory_bold",
                message=(
                    f"Dialogue entry {idx}: contradictory \\b1 and \\b0"
                ),
                location=location,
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
            location=location or f"Dialogue entry {idx}",
        )

    return arabic_tuple, emoji_issue, tag_tuple, pos_issue


def validate_document(
    doc: SubtitleDocument,
    installed_fonts: Optional[Iterable[str]] = None,
    *,
    cache_key: Optional[SubtitleDocument] = None,
) -> List[CompatIssue]:
    """Run all compatibility checks on an ASS/SSA document and return issues.

    ``cache_key`` may be passed when validating a shallow snapshot of a live
    document (e.g. from a background thread) so the live document's per-entry
    cache is reused and warmed safely.
    """
    issues: List[CompatIssue] = []
    # Build O(1) style spacing lookup (first-wins, matching get_style_by_name).
    style_spacing: Dict[str, str] = {}
    for style in doc.styles:
        issues.extend(_check_colors(style))
        issues.extend(_check_scales(style))
        if style.name not in style_spacing:
            style_spacing[style.name] = str(style.spacing) if style.spacing != 0 else ""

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
    emoji_issues: List[CompatIssue] = []
    tag_issues: List[CompatIssue] = []
    pos_issues: List[CompatIssue] = []

    spacing_get = style_spacing.get
    arabic_extend = arabic_issues.extend
    emoji_append = emoji_issues.append
    tag_extend = tag_issues.extend
    pos_append = pos_issues.append

    if old_cache is not None and new_cache is not None:
        old_get = old_cache.get
        for entry in doc.entries:
            eid = id(entry)
            idx = entry.index
            text = entry.text
            style_name = entry.style
            spacing_str = spacing_get(style_name, "")
            key = (idx, text, style_name, spacing_str, res_w, res_h)
            hit = old_get(eid)
            if hit is not None and hit[0] == key:
                arabic_t, emoji_iss, tag_t, pos_iss = hit[1]
                new_cache[eid] = hit
            else:
                res = _validate_entry(idx, text, style_name, spacing_str, res_w, res_h)
                arabic_t, emoji_iss, tag_t, pos_iss = res
                new_cache[eid] = (key, res)
            if arabic_t:
                arabic_extend(arabic_t)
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
            idx = entry.index
            text = entry.text
            style_name = entry.style
            spacing_str = spacing_get(style_name, "")
            arabic_t, emoji_iss, tag_t, pos_iss = _validate_entry(
                idx, text, style_name, spacing_str, res_w, res_h
            )
            if arabic_t:
                arabic_extend(arabic_t)
            if emoji_iss is not None:
                emoji_append(emoji_iss)
            if tag_t:
                tag_extend(tag_t)
            if pos_iss is not None:
                pos_append(pos_iss)

    # Preserve exact category ordering: styles -> fonts -> arabic -> emoji -> tags -> position.
    issues.extend(arabic_issues)
    issues.extend(emoji_issues)
    issues.extend(tag_issues)
    issues.extend(pos_issues)
    return issues


def _check_colors(style: ASSStyle) -> List[CompatIssue]:
    issues: List[CompatIssue] = []
    fields = (
        (style.primary_color, "PrimaryColour"),
        (style.secondary_color, "SecondaryColour"),
        (style.outline_color, "OutlineColour"),
        (style.back_color, "BackColour"),
    )
    for value, field_name in fields:
        if not is_valid_ass_color(value):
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
        elif (
            field_name == "PrimaryColour"
            and parse_ass_color(value)[3] == 255
        ):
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
    )


def _spacing_issue(entry, detail: str) -> CompatIssue:
    """Build a text.arabic_spacing issue (``detail`` describes the spacing)."""
    return _spacing_issue_fields(entry.index, entry.style, detail)


def _check_spacing_arabic(doc: SubtitleDocument) -> List[CompatIssue]:
    issues: List[CompatIssue] = []
    style_map: Dict[str, ASSStyle] = {}
    for s in doc.styles:
        if s.name not in style_map:
            style_map[s.name] = s
    for entry in doc.entries:
        if entry.text.isascii() or not ARABIC_RE.search(entry.text):
            continue
        style = style_map.get(entry.style)
        if style is not None and style.spacing != 0:
            issues.append(_spacing_issue(entry, str(style.spacing)))
        for tag in extract_override_tags(entry.text):
            if tag.name == "fsp" and tag.args and tag.args[0] != "0":
                issues.append(_spacing_issue(entry, f"\\fsp {tag.args[0]}"))
                break
    return issues


def _check_emoji(doc: SubtitleDocument) -> List[CompatIssue]:
    issues: List[CompatIssue] = []
    for entry in doc.entries:
        if not entry.text.isascii() and EMOJI_RE.search(entry.text):
            issues.append(CompatIssue(
                severity=CompatSeverity.INFO,
                code="text.emoji",
                message=(
                    f"Dialogue entry {entry.index}: contains emoji, which may "
                    f"render inconsistently without an emoji-capable font"
                ),
                location=f"Dialogue entry {entry.index}",
            ))
    return issues


def _check_override_tags(doc: SubtitleDocument) -> List[CompatIssue]:
    issues: List[CompatIssue] = []
    for entry in doc.entries:
        text = entry.text
        tags = extract_override_tags(text)

        if has_unbalanced_braces(text):
            issues.append(CompatIssue(
                severity=CompatSeverity.ERROR,
                code="tags.unbalanced_braces",
                message=(
                    f"Dialogue entry {entry.index}: unbalanced {{ }} in "
                    f"override tags"
                ),
                location=f"Dialogue entry {entry.index}",
            ))

        names = [t.name for t in tags]
        has_pos = "pos" in names
        has_move = "move" in names
        if has_pos and has_move:
            issues.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="tags.pos_move_conflict",
                message=(
                    f"Dialogue entry {entry.index}: mixes \\pos and \\move "
                    f"(use one)"
                ),
                location=f"Dialogue entry {entry.index}",
            ))

        if names.count("an") > 1 or names.count("a") > 1:
            issues.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="tags.duplicate_position",
                message=(
                    f"Dialogue entry {entry.index}: duplicate alignment tag"
                ),
                location=f"Dialogue entry {entry.index}",
            ))

        b_args = [t.args[0] for t in tags if t.name == "b" and t.args]
        if "1" in b_args and "0" in b_args:
            issues.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="tags.contradictory_bold",
                message=(
                    f"Dialogue entry {entry.index}: contradictory \\b1 and \\b0"
                ),
                location=f"Dialogue entry {entry.index}",
            ))

        for tag in tags:
            if tag.name == "blur" and tag.args:
                try:
                    arg = float(tag.args[0])
                except ValueError:
                    continue
                if arg > BLUR_MAX_WARN:
                    issues.append(CompatIssue(
                        severity=CompatSeverity.WARNING,
                        code="tags.excessive_blur",
                        message=(
                            f"Dialogue entry {entry.index}: \\blur value {arg} "
                            f"is extremely large"
                        ),
                        location=f"Dialogue entry {entry.index}",
                        fix={"kind": "blur", "entry_index": entry.index},
                    ))

        renderer_names = sorted(
            {t.name for t in tags if t.name in RENDERER_DEPENDENT_TAGS}
        )
        if renderer_names:
            issues.append(CompatIssue(
                severity=CompatSeverity.INFO,
                code="tags.renderer_dependent",
                message=(
                    f"Dialogue entry {entry.index}: uses renderer-dependent "
                    f"tag(s): {renderer_names} (may render differently across "
                    f"players)"
                ),
                location=f"Dialogue entry {entry.index}",
            ))
    return issues


def _check_position_bounds(doc: SubtitleDocument) -> List[CompatIssue]:
    issues: List[CompatIssue] = []
    try:
        # Some writers emit "640.0"; int() alone would silently disable the
        # check for those, so parse as float first.
        w = int(float(doc.metadata.get("PlayResX", "")))
        h = int(float(doc.metadata.get("PlayResY", "")))
    except (ValueError, TypeError):
        return issues

    for entry in doc.entries:
        pos = get_positioning(entry.text)
        if pos is None:
            continue
        if pos["kind"] == "pos":
            x, y = pos["x"], pos["y"]
        elif pos["kind"] == "move":
            x, y = pos["x2"], pos["y2"]
        else:
            continue
        if x < 0 or y < 0 or x > w or y > h:
            issues.append(CompatIssue(
                severity=CompatSeverity.WARNING,
                code="position.out_of_bounds",
                message=(
                    f"Dialogue entry {entry.index}: \\pos ({x},{y}) is outside "
                    f"the script resolution ({w}x{h})"
                ),
                location=f"Dialogue entry {entry.index}",
            ))
    return issues
