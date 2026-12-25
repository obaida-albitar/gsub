"""Formatting-aware text transformations used by subtitle editing commands.

The model stores line breaks as newlines for every format; the ASS serializer
converts them to ``\\N`` on disk. None of these helpers changes document state.
"""

from dataclasses import dataclass
import html
import re
import unicodedata

from gsub.bidi import (
    detect_text_direction as detect_text_direction,
    fix_rtl_punctuation as fix_rtl_punctuation,
    strip_bidi_controls as strip_bidi_controls,
    wrap_ltr as wrap_ltr,
    wrap_rtl as wrap_rtl,
)
from gsub.models import SubtitleFormat
from gsub.parsers.ass_tags import (
    BLOCK_PATTERN,
    extract_override_tags,
    has_unbalanced_braces,
    parse_override_block,
)


_HTML_TAG = re.compile(r"</?([A-Za-z][\w.:-]*)(?:[^>\"']|\"[^\"]*\"|'[^']*')*/?>")
_ENTITY = re.compile(r"&(?:#[0-9]+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);")
_TIMED_TAGS = {"t", "move", "fad", "fade", "k", "kf", "ko", "kt", "p", "pbo"}
_GLOBAL_TAGS = {"pos", "org", "clip", "iclip", "an", "a", "q", "wrapstyle"}
SRT_CONTAINER_TAGS = frozenset({
    "b", "i", "u", "s", "strike", "font", "span", "ruby", "rt", "c", "v",
})
_SRT_CONTAINER_TAGS = SRT_CONTAINER_TAGS
SRT_BREAK_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
SRT_TAG_RE = re.compile(
    r"<br\s*/?>"
    r"|</?(?:b|i|u|s|strike|font|span|ruby|rt|c|v)(?=[\s/>.])"
    r"(?:[^>\"']|\"[^\"]*\"|'[^']*')*>",
    re.IGNORECASE,
)


def is_ass(format_: SubtitleFormat) -> bool:
    return format_ in (SubtitleFormat.ASS, SubtitleFormat.SSA)


@dataclass(frozen=True)
class _Piece:
    raw: str
    visible: str


def _update_ass_drawing(body: str, drawing: bool) -> bool:
    """Track ASS vector drawing mode (``\\p>=1``, ``\\p0``/``\\p``, ``\\r``)."""
    if "\\" not in body:
        return drawing
    for tag in parse_override_block(body):
        if tag.name == "r":
            drawing = False
        elif tag.name == "p":
            if not tag.args:
                drawing = False
            else:
                try:
                    drawing = int(float(tag.args[0].strip())) >= 1
                except ValueError:
                    pass
    return drawing


def _pieces(text: str, format_: SubtitleFormat) -> list[_Piece]:
    """Tokenize markup and escape sequences without rewriting their spelling."""
    result = []
    offset = 0
    ass = is_ass(format_)
    drawing = False
    while offset < len(text):
        if ass:
            token = BLOCK_PATTERN.match(text, offset)
            if token:
                result.append(_Piece(token.group(), ""))
                drawing = _update_ass_drawing(token.group(1), drawing)
                offset = token.end()
                continue
            if drawing:
                next_block = BLOCK_PATTERN.search(text, offset)
                end = next_block.start() if next_block else len(text)
                result.append(_Piece(text[offset:end], ""))
                offset = end
                continue
            if text[offset:offset + 2] in (r"\N", r"\n", r"\h"):
                raw = text[offset:offset + 2]
                result.append(_Piece(raw, "\u00a0" if raw == r"\h" else "\n"))
                offset += 2
                continue
        else:
            br = SRT_BREAK_RE.match(text, offset)
            if br:
                result.append(_Piece(br.group(), "\n"))
                offset = br.end()
                continue
            token = SRT_TAG_RE.match(text, offset)
            if token:
                result.append(_Piece(token.group(), ""))
                offset = token.end()
                continue
            entity = _ENTITY.match(text, offset)
            if entity:
                result.append(_Piece(entity.group(), html.unescape(entity.group())))
                offset = entity.end()
                continue
        result.append(_Piece(text[offset], text[offset]))
        offset += 1
    return result


def visible_text(text: str, format_: SubtitleFormat) -> str:
    """Return text used to decide whether a split has two nonempty sides."""
    return "".join(piece.visible for piece in _pieces(text, format_))


def _check_ass(text: str, *, retiming: bool) -> None:
    if has_unbalanced_braces(text):
        raise ValueError("Fix the unbalanced ASS formatting braces before editing this subtitle.")
    names = {tag.name.lower() for tag in extract_override_tags(text)}
    unsupported = _TIMED_TAGS if retiming else {"p", "pbo", "k", "kf", "ko", "kt"}
    if names & unsupported:
        raise ValueError(
            "This subtitle contains drawing, karaoke, or timed ASS effects; "
            "edit those effects manually before using this operation."
        )


def _srt_stack(text: str, end: int | None = None) -> list[tuple[str, str]]:
    """Validate nested SRT/WebVTT tags, returning tags still open at ``end``."""
    stack = []
    at_end = None
    for match in _HTML_TAG.finditer(text):
        if end is not None and at_end is None and match.start() >= end:
            at_end = list(stack)
        raw, raw_name = match.group(), match.group(1).lower()
        name = raw_name.split(".", 1)[0]
        if name not in _SRT_CONTAINER_TAGS:
            raise ValueError(f"The <{raw_name}> tag cannot be split safely.")
        if raw.endswith("/>"):
            raise ValueError("Self-closing formatting tags cannot be split safely.")
        if raw.startswith("</"):
            if not stack or stack[-1][0] != name:
                raise ValueError("Fix the unbalanced subtitle formatting tags before splitting.")
            stack.pop()
        else:
            stack.append((name, raw))
    if end is not None and at_end is None:
        at_end = list(stack)
    if stack:
        raise ValueError("Fix the unbalanced subtitle formatting tags before splitting.")
    return at_end or []


def split_text(text: str, format_: SubtitleFormat, offset: int) -> tuple[str, str]:
    """Split at an editor offset, preserving static formatting on both sides.

    ASS editor offsets omit override blocks. SRT editor offsets include the
    original markup because its text editor displays that markup directly.
    """
    if not isinstance(offset, int):
        raise ValueError("Choose a text position inside the subtitle.")
    if is_ass(format_):
        _check_ass(text, retiming=True)
        clean_offset = 0
        raw_offset = 0
        cut = None
        history = []
        for piece in _pieces(text, format_):
            if clean_offset == offset:
                cut = raw_offset
                break
            if piece.visible:
                # ASS escape sequences occupy two editor characters, although
                # their rendered representation is a single character.
                clean_offset += len(piece.raw)
            else:
                history.append(piece.raw)
            raw_offset += len(piece.raw)
            if clean_offset > offset:
                raise ValueError("Place the cursor outside the ASS escape sequence.")
        if cut is None:
            if clean_offset == offset:
                cut = len(text)
            else:
                raise ValueError("Choose a text position inside the subtitle.")
        left = text[:cut].rstrip()
        right = text[cut:].lstrip()

        # Positioning and alignment apply to the entire ASS event, even when
        # their block appears after the cursor. Keep that effect on the first
        # half as well. Conflicting duplicate global tags are ambiguous across
        # renderers, so require the user to resolve them first.
        globals_seen = {}
        left_globals = []
        for block in BLOCK_PATTERN.finditer(text):
            for tag in extract_override_tags(block.group()):
                if tag.name not in _GLOBAL_TAGS:
                    continue
                previous = globals_seen.setdefault(tag.name, tag.raw)
                if previous != tag.raw:
                    raise ValueError("Resolve conflicting ASS position/alignment tags before splitting.")
                if block.start() >= cut:
                    left_globals.append(tag.raw)
        if left_globals:
            left = "{" + "".join(left_globals) + "}" + left
        right = "".join(history) + right
    else:
        if not 0 <= offset <= len(text):
            raise ValueError("Choose a text position inside the subtitle.")
        for pattern in (_HTML_TAG, _ENTITY):
            if any(match.start() < offset < match.end() for match in pattern.finditer(text)):
                raise ValueError("Place the cursor outside the formatting tag or character entity.")
        opened = _srt_stack(text, offset)
        left = text[:offset].rstrip()
        right = text[offset:].lstrip()
        left += "".join(f"</{name}>" for name, _raw in reversed(opened))
        right = "".join(raw for _name, raw in opened) + right
    if not visible_text(left, format_).strip() or not visible_text(right, format_).strip():
        raise ValueError("Place the cursor between two nonempty parts of the subtitle.")
    return left, right


def ass_global_tags(text: str) -> tuple[str, ...]:
    """Conservative signature for formatting that applies to an entire event."""
    return tuple(tag.raw for tag in extract_override_tags(text) if tag.name in _GLOBAL_TAGS)


def merge_texts(texts: list[str], format_: SubtitleFormat) -> str:
    """Join cues on separate lines without leaking their local ASS overrides."""
    if not texts:
        return ""
    if not is_ass(format_):
        # Cues must each be independently valid before being combined.
        for text in texts:
            _srt_stack(text)
        return "\n".join(texts)
    for text in texts:
        _check_ass(text, retiming=True)
    signatures = [ass_global_tags(text) for text in texts]
    if any(signature != signatures[0] for signature in signatures[1:]):
        raise ValueError("Subtitles with different ASS positioning/alignment tags cannot be merged.")
    result = [texts[0]]
    for previous, current in zip(texts, texts[1:]):
        local_tags = any(tag.name not in _GLOBAL_TAGS for tag in extract_override_tags(previous))
        result.append((r"{\r}" if local_tags else "") + current)
    return "\n".join(result)


def rebalance_text(
    text: str,
    format_: SubtitleFormat,
    max_line_length: int = 42,
    max_lines: int = 2,
) -> str:
    """Reflow at word boundaries, selecting balanced lines up to ``max_lines``.

    Short text becomes one line. A long unbroken word is left intact. Original
    markup tokens and character entities retain their spelling and order.
    """
    if max_line_length < 1:
        raise ValueError("The maximum line length must be positive.")
    if max_lines < 1:
        raise ValueError("The maximum line count must be positive.")
    if is_ass(format_):
        _check_ass(text, retiming=False)
    elif SRT_BREAK_RE.search(text):
        raise ValueError("Replace <br> tags with line breaks before rebalancing this subtitle.")
    pieces = _pieces(text, format_)
    normalized = []
    visible_before = 0
    previous_space = True
    gaps = []
    for piece in pieces:
        if not piece.visible:
            normalized.append(piece)
        elif piece.visible.isspace() and piece.visible != "\u00a0":
            if not previous_space:
                gaps.append((len(normalized), visible_before))
                normalized.append(_Piece(" ", " "))
                previous_space = True
                visible_before += 1
        else:
            normalized.append(piece)
            visible_before += len(piece.visible)
            previous_space = False
    # Remove trailing whitespace without moving any closing formatting tags.
    if previous_space and gaps:
        index, _ = gaps.pop()
        normalized.pop(index)
        visible_before -= 1
    total = visible_before
    if total > max_line_length and gaps and max_lines >= 2:
        if max_lines == 2:
            # Penalize overflowing either line first, then choose the most balanced
            # pair. Do not split a word merely to satisfy the preferred length.
            def score(gap):
                _index, left = gap
                right = total - left - 1
                overflow = max(0, left - max_line_length) + max(0, right - max_line_length)
                return overflow, abs(left - right)

            index, _ = min(gaps, key=score)
            normalized[index] = _Piece("\n", "\n")
        else:
            # Find balanced break positions across up to max_lines lines.
            # Try increasing line counts from 2..max_lines, stopping as soon as
            # all lines fit within max_line_length, else taking the best
            # max_lines-way split.
            best_breaks: list[int] = []
            best_key = None
            gap_positions = [pos for _idx, pos in gaps]

            def _eval_breaks(chosen_gap_indices: list[int]) -> tuple[tuple[int, int, int], list[int]]:
                cuts = [gap_positions[gi] for gi in chosen_gap_indices]
                lengths = []
                prev = 0
                for c in cuts:
                    lengths.append(c - prev)
                    prev = c + 1
                lengths.append(total - prev)
                overflow = sum(max(0, ln - max_line_length) for ln in lengths)
                spread = max(lengths) - min(lengths)
                return (overflow, len(lengths), spread), chosen_gap_indices

            # Dynamic programming over gap indices for k = 2..min(max_lines, len(gaps)+1)
            max_k = min(max_lines, len(gaps) + 1)
            for k in range(2, max_k + 1):
                # Greedy balanced target positions followed by DP refinement when small
                if len(gaps) <= 64:
                    # DP: dp[lines_used][last_gap_idx] -> (overflow, spread_sq_sum, prev_gap)
                    # Note: 0-based gap index, -1 means start.
                    target = total / k
                    dp = [{} for _ in range(k)]
                    dp[0][-1] = (0, 0.0, [])
                    for step in range(1, k):
                        for prev_gi, (ov, sq, path) in dp[step - 1].items():
                            prev_pos = 0 if prev_gi == -1 else gap_positions[prev_gi] + 1
                            for gi in range(prev_gi + 1, len(gaps)):
                                line_len = gap_positions[gi] - prev_pos
                                new_ov = ov + max(0, line_len - max_line_length)
                                new_sq = sq + (line_len - target) ** 2
                                cand = (new_ov, new_sq, path + [gi])
                                existing = dp[step].get(gi)
                                if existing is None or cand[:2] < existing[:2]:
                                    dp[step][gi] = cand
                    for last_gi, (ov, sq, path) in dp[k - 1].items():
                        prev_pos = gap_positions[last_gi] + 1
                        last_len = total - prev_pos
                        final_ov = ov + max(0, last_len - max_line_length)
                        final_sq = sq + (last_len - target) ** 2
                        key = (final_ov, k, int(round(final_sq * 100)))
                        if best_key is None or key < best_key:
                            best_key = key
                            best_breaks = path
                else:
                    # Linear greedy fallback for huge cues
                    breaks = []
                    line_start = 0
                    for gi, pos in enumerate(gap_positions):
                        if len(breaks) >= k - 1:
                            break
                        next_pos = gap_positions[gi + 1] if gi + 1 < len(gap_positions) else total
                        if (
                            pos - line_start > max_line_length
                            or next_pos - line_start > max_line_length
                        ):
                            breaks.append(gi)
                            line_start = pos + 1
                    if breaks:
                        key, brk = _eval_breaks(breaks)
                        if best_key is None or key < best_key:
                            best_key = key
                            best_breaks = brk
                if best_key is not None and best_key[0] == 0:
                    break

            for gi in best_breaks:
                idx, _ = gaps[gi]
                normalized[idx] = _Piece("\n", "\n")
    return "".join(piece.raw for piece in normalized)


def transform_case(text: str, fmt: SubtitleFormat, mode: str) -> str:
    """Transform letter case of visible text while preserving tags and escapes.

    Supported ``mode`` values: ``"upper"``, ``"lower"``, ``"title"``, ``"sentence"``.
    """
    if mode not in ("upper", "lower", "title", "sentence"):
        raise ValueError(f"Unsupported case transform mode: {mode!r}")
    if not text:
        return text

    pieces = _pieces(text, fmt)
    out: list[str] = []
    # Track state across visible characters for title and sentence modes.
    prev_was_word_char = False
    prev_was_apostrophe_in_word = False
    at_sentence_start = True

    for piece in pieces:
        # Preserve tags, entities, ASS escapes (\N, \n, \h), and breaks verbatim.
        if not piece.visible or piece.raw != piece.visible:
            out.append(piece.raw)
            if piece.visible == "\n":
                prev_was_word_char = False
                prev_was_apostrophe_in_word = False
            elif piece.visible == "\u00a0":
                prev_was_word_char = False
                prev_was_apostrophe_in_word = False
            continue

        ch = piece.raw
        if mode == "upper":
            out.append(ch.upper())
        elif mode == "lower":
            out.append(ch.lower())
        elif mode == "title":
            if ch.isalpha():
                if not prev_was_word_char and not prev_was_apostrophe_in_word:
                    out.append(ch.upper())
                else:
                    out.append(ch.lower())
                prev_was_word_char = True
                prev_was_apostrophe_in_word = False
            elif unicodedata.category(ch).startswith("M"):
                out.append(ch)
            elif ch in ("'", "\u2019") and prev_was_word_char:
                out.append(ch)
                prev_was_word_char = False
                prev_was_apostrophe_in_word = True
            elif ch.isdigit() or ch == "_":
                out.append(ch)
                prev_was_word_char = True
                prev_was_apostrophe_in_word = False
            else:
                out.append(ch)
                prev_was_word_char = False
                prev_was_apostrophe_in_word = False
        else:  # sentence
            if ch.isalpha():
                out.append(ch.upper() if at_sentence_start else ch.lower())
                at_sentence_start = False
            else:
                out.append(ch)
                if ch in ".!?":
                    at_sentence_start = True
    return "".join(out)


def strip_formatting_tags(text: str, fmt: SubtitleFormat) -> str:
    """Remove formatting tags (and ASS vector drawings) while keeping visible text."""
    if not text:
        return text
    if is_ass(fmt):
        parts: list[str] = []
        drawing = False
        offset = 0
        for block in BLOCK_PATTERN.finditer(text):
            if not drawing and block.start() > offset:
                parts.append(text[offset:block.start()])
            drawing = _update_ass_drawing(block.group(1), drawing)
            offset = block.end()
        if not drawing and offset < len(text):
            parts.append(text[offset:])
        return "".join(parts)
    result = SRT_BREAK_RE.sub("\n", text)
    return SRT_TAG_RE.sub("", result)


_SDH_BRACKET_RE = re.compile(r"\[[^\[\]\n]*\]|\([^\(\)\n]*\)")
_SDH_SPEAKER_RE = re.compile(r"^(?:[A-Z][A-Z0-9 .'\-]{0,29}):[ \t]*")


def _extract_unmatched_srt_tags(tags: list[str]) -> tuple[list[str], list[str]]:
    """Return ``(unmatched_closing, unclosed_opening)`` from dropped SRT/VTT tags."""
    unmatched_closing: list[str] = []
    open_stack: list[tuple[str, str]] = []
    for raw in tags:
        m = _HTML_TAG.fullmatch(raw)
        if not m or raw.endswith("/>"):
            continue
        base = m.group(1).lower().split(".", 1)[0]
        if raw.startswith("</"):
            if open_stack and open_stack[-1][0] == base:
                open_stack.pop()
            else:
                unmatched_closing.append(raw)
        else:
            open_stack.append((base, raw))
    return unmatched_closing, [raw for _base, raw in open_stack]


def _tokenize_sdh_segments(
    text: str, ass: bool
) -> tuple[list[list[tuple[str, str]]], list[str]]:
    """Split *text* into break-separated segments of ``(kind, raw)`` tokens.

    ``kind`` is ``"tag"`` (ASS override block, ASS drawing run, or SRT/VTT
    non-break tag), ``"escape"`` (ASS ``\\h``), or ``"text"``.
    """
    segments: list[list[tuple[str, str]]] = [[]]
    breaks: list[str] = []
    pos = 0
    n = len(text)
    drawing = False
    while pos < n:
        if text[pos] == "\n":
            breaks.append("\n")
            segments.append([])
            pos += 1
            continue
        if ass:
            m = BLOCK_PATTERN.match(text, pos)
            if m:
                segments[-1].append(("tag", m.group()))
                drawing = _update_ass_drawing(m.group(1), drawing)
                pos = m.end()
                continue
            if drawing:
                next_nl = text.find("\n", pos)
                next_blk = BLOCK_PATTERN.search(text, pos)
                end = n
                if next_nl != -1:
                    end = min(end, next_nl)
                if next_blk is not None:
                    end = min(end, next_blk.start())
                segments[-1].append(("tag", text[pos:end]))
                pos = end
                continue
            if text[pos:pos + 2] in (r"\N", r"\n"):
                breaks.append(text[pos:pos + 2])
                segments.append([])
                pos += 2
                continue
            if text[pos:pos + 2] == r"\h":
                segments[-1].append(("escape", r"\h"))
                pos += 2
                continue
            next_nl = text.find("\n", pos)
            next_blk = BLOCK_PATTERN.search(text, pos)
            end = n
            if next_nl != -1:
                end = min(end, next_nl)
            if next_blk is not None:
                end = min(end, next_blk.start())
            esc_idx = text.find("\\", pos, end)
            while esc_idx != -1:
                if text[esc_idx:esc_idx + 2] in (r"\N", r"\n", r"\h"):
                    end = esc_idx
                    break
                esc_idx = text.find("\\", esc_idx + 1, end)
            segments[-1].append(("text", text[pos:end]))
            pos = end
        else:
            br = SRT_BREAK_RE.match(text, pos)
            if br:
                breaks.append(br.group())
                segments.append([])
                pos = br.end()
                continue
            m = SRT_TAG_RE.match(text, pos)
            if m:
                segments[-1].append(("tag", m.group()))
                pos = m.end()
                continue
            next_nl = text.find("\n", pos)
            next_tag = SRT_TAG_RE.search(text, pos)
            end = n
            if next_nl != -1:
                end = min(end, next_nl)
            if next_tag is not None:
                end = min(end, next_tag.start())
            segments[-1].append(("text", text[pos:end]))
            pos = end
    return segments, breaks


def _segment_has_visible(tokens: list[tuple[str, str]]) -> bool:
    for kind, raw in tokens:
        if kind == "escape":
            return True
        if kind == "text" and raw.strip():
            return True
    return False


def strip_sdh_annotations(text: str, fmt: SubtitleFormat) -> str:
    """Remove SDH/CC cues ([...], (...), SPEAKER:) while preserving markup."""
    if not text:
        return text

    ass = is_ass(fmt)
    segments, breaks = _tokenize_sdh_segments(text, ass)
    kept: list[tuple[str | None, list[str], bool]] = []  # (break_before, parts, is_blank)
    pending_break: str | None = None
    pending_dropped_tags: list[str] = []

    for idx, seg in enumerate(segments):
        brk_after = breaks[idx] if idx < len(breaks) else None
        had_visible_before = _segment_has_visible(seg)

        # Strip bracketed/parenthesized cues in plain text runs
        cleaned: list[tuple[str, str]] = [
            (kind, _SDH_BRACKET_RE.sub("", raw) if kind == "text" else raw)
            for kind, raw in seg
        ]

        # Strip leading speaker label at start of segment (including after \N or <br>)
        at_line_start = True
        after_speaker: list[tuple[str, str]] = []
        for kind, raw in cleaned:
            if kind == "tag":
                after_speaker.append((kind, raw))
            elif kind == "escape":
                after_speaker.append((kind, raw))
                at_line_start = False
            else:
                if at_line_start:
                    stripped = raw.lstrip(" \t")
                    m_spk = _SDH_SPEAKER_RE.match(stripped)
                    if m_spk:
                        leading_ws = raw[:len(raw) - len(stripped)]
                        raw = leading_ws + stripped[m_spk.end():]
                    if raw.strip():
                        at_line_start = False
                after_speaker.append((kind, raw))

        # Collapse double spaces inside plain text runs
        after_speaker = [
            (kind, re.sub(r"[ \t]{2,}", " ", raw) if kind == "text" else raw)
            for kind, raw in after_speaker
        ]

        has_visible_after = _segment_has_visible(after_speaker)
        has_tags = any(kind == "tag" for kind, _raw in after_speaker)

        if had_visible_before and not has_visible_after:
            # Segment was emptied by SDH removal: drop it and preserve its tags.
            pending_dropped_tags.extend(
                raw for kind, raw in after_speaker if kind == "tag"
            )
            if kept and pending_break is None:
                pending_break = brk_after
            continue

        if not has_visible_after and not has_tags:
            # Pure blank segment: ignore leading blanks, keep interior blanks.
            if not kept:
                continue
            brk_to_use = pending_break
            kept.append((brk_to_use, [""], True))
            pending_break = brk_after
            continue

        # Trim stray horizontal whitespace at segment boundaries (even around tags)
        first_vis: int | None = None
        last_vis: int | None = None
        for t_idx, (kind, raw) in enumerate(after_speaker):
            if kind == "escape" or (kind == "text" and raw.strip()):
                if first_vis is None:
                    first_vis = t_idx
                last_vis = t_idx

        parts: list[str] = []
        for t_idx, (kind, raw) in enumerate(after_speaker):
            if kind == "text" and first_vis is not None and last_vis is not None:
                if t_idx < first_vis or t_idx > last_vis:
                    raw = ""
                else:
                    if t_idx == first_vis:
                        raw = raw.lstrip(" \t")
                    if t_idx == last_vis:
                        raw = raw.rstrip(" \t")
            if raw:
                parts.append(raw)

        if pending_dropped_tags:
            if ass:
                parts = pending_dropped_tags + parts
            else:
                unmatched_closing, unclosed_opening = _extract_unmatched_srt_tags(
                    pending_dropped_tags
                )
                if unmatched_closing and kept:
                    # Attach unmatched closing tags to the last non-blank kept segment
                    target_idx = len(kept) - 1
                    while target_idx > 0 and kept[target_idx][2]:
                        target_idx -= 1
                    kept[target_idx][1].extend(unmatched_closing)
                if unclosed_opening:
                    parts = unclosed_opening + parts
            pending_dropped_tags = []

        brk_to_use = pending_break if kept else None
        kept.append((brk_to_use, parts, False))
        pending_break = brk_after

    # Drop trailing blank segments before attaching any trailing dropped tags
    while kept and kept[-1][2]:
        kept.pop()

    if pending_dropped_tags and kept:
        if ass:
            kept[-1][1].extend(pending_dropped_tags)
        else:
            unmatched_closing, _unclosed_opening = _extract_unmatched_srt_tags(
                pending_dropped_tags
            )
            if unmatched_closing:
                kept[-1][1].extend(unmatched_closing)

    if not kept:
        return ""

    out: list[str] = []
    for brk, parts, _is_blank in kept:
        if brk is not None:
            out.append(brk)
        out.extend(parts)
    return "".join(out)
