"""Formatting-aware RTL / BiDi text helpers for subtitles.

Preserves ASS ``{...}`` override blocks, ASS vector drawing runs (``\\p1``..``\\p0``),
ASS ``\\N``/``\\n``/``\\h`` escapes, and SRT/WebVTT HTML tags while operating purely
on visible text. Re-exported from :mod:`gsub.text_operations`.
"""

from __future__ import annotations

import html
import re
from typing import Literal
import unicodedata

from gsub.models import SubtitleFormat
from gsub.parsers.ass_tags import BLOCK_PATTERN, parse_override_block

LRM = "\u200e"
RLM = "\u200f"
ALM = "\u061c"
LRE = "\u202a"
RLE = "\u202b"
PDF = "\u202c"
LRO = "\u202d"
RLO = "\u202e"
LRI = "\u2066"
RLI = "\u2067"
FSI = "\u2068"
PDI = "\u2069"

BIDI_CONTROLS_RE = re.compile(r"[\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]")

_SRT_BREAK_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
# Unified SRT / WebVTT tag pattern:
# - <br> / <br/>
# - HTML-style styling tags (with quoted attributes and optional WebVTT classes)
# - WebVTT cue span tags (<c>, <v>, <lang>) whose annotation text may contain
#   literal apostrophes/quotes and cannot cross '<' or '>'
# - WebVTT inline karaoke timestamp tags (<MM:SS.mmm> or <HH:MM:SS.mmm>)
SRT_VTT_TAG_RE = re.compile(
    r"<br\s*/?>"
    r"|</?(?:b|i|u|s|strike|font|span|ruby|rt)(?=[\s/>.])"
    r"(?:[^>\"']|\"[^\"]*\"|'[^']*')*>"
    r"|</?(?:c|v|lang)(?=[\s/>.])[^<>]*>"
    r"|<(?:[0-9]{2,}:)?[0-9]{2}:[0-9]{2}\.[0-9]{3}>",
    re.IGNORECASE,
)
_SRT_TAG_RE = SRT_VTT_TAG_RE
_ENTITY_RE = re.compile(r"&(?:#[0-9]+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);")

_LEADING_DASH_RE = re.compile(r"^([-–—][ \t]*)")
_LEADING_TERMINAL_PUNCT_RE = re.compile(r"^([.!?؟,،;؛:]+)")
_TERMINAL_PUNCT_CHARS = frozenset(".!?؟,،;؛:…")


def _is_ass(fmt: SubtitleFormat) -> bool:
    return fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA)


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


def _split_line_tokens(
    text: str, fmt: SubtitleFormat
) -> tuple[list[list[tuple[str, str]]], list[str]]:
    """Split ``text`` into break-separated lines of ``(kind, raw)`` tokens.

    ``kind`` is ``"tag"`` (ASS override block, ASS drawing run, or SRT/VTT
    non-break tag), ``"escape"`` (ASS ``\\h``), or ``"text"``.
    """
    ass = _is_ass(fmt)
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
            br = _SRT_BREAK_RE.match(text, pos)
            if br:
                breaks.append(br.group())
                segments.append([])
                pos = br.end()
                continue
            m = _SRT_TAG_RE.match(text, pos)
            if m:
                segments[-1].append(("tag", m.group()))
                pos = m.end()
                continue
            next_nl = text.find("\n", pos)
            next_tag = _SRT_TAG_RE.search(text, pos)
            end = n
            if next_nl != -1:
                end = min(end, next_nl)
            if next_tag is not None:
                end = min(end, next_tag.start())
            segments[-1].append(("text", text[pos:end]))
            pos = end
    return segments, breaks


def _join_line_tokens(
    segments: list[list[tuple[str, str]]], breaks: list[str]
) -> str:
    parts: list[str] = []
    for idx, seg in enumerate(segments):
        if idx > 0:
            parts.append(breaks[idx - 1])
        for _kind, raw in seg:
            parts.append(raw)
    return "".join(parts)


def _visible_from_tokens(tokens: list[tuple[str, str]], ass: bool) -> str:
    out: list[str] = []
    for kind, raw in tokens:
        if kind == "escape":
            out.append("\u00a0")
        elif kind == "text":
            if not ass and "&" in raw:
                out.append(_ENTITY_RE.sub(lambda m: html.unescape(m.group()), raw))
            else:
                out.append(raw)
    return "".join(out)


def detect_text_direction(
    text: str, fmt: SubtitleFormat = SubtitleFormat.SRT
) -> Literal["rtl", "ltr", "neutral"]:
    """Detect primary text direction on visible text using Unicode BiDi classes."""
    if not text:
        return "neutral"
    ass = _is_ass(fmt)
    segments, _breaks = _split_line_tokens(text, fmt)
    for seg in segments:
        vis = _visible_from_tokens(seg, ass)
        for ch in vis:
            bd = unicodedata.bidirectional(ch)
            if bd in ("R", "AL"):
                return "rtl"
            if bd == "L":
                return "ltr"
    return "neutral"


def _line_is_rtl(tokens: list[tuple[str, str]], ass: bool) -> bool:
    """Return True when a line's visible script characters are RTL."""
    vis = _visible_from_tokens(tokens, ass)
    rtl_count = 0
    ltr_count = 0
    first_strong: str | None = None
    for ch in vis:
        if unicodedata.category(ch) == "Cf":
            continue
        bd = unicodedata.bidirectional(ch)
        if bd in ("R", "AL"):
            rtl_count += 1
            if first_strong is None:
                first_strong = "rtl"
        elif bd == "L":
            ltr_count += 1
            if first_strong is None:
                first_strong = "ltr"
    return rtl_count > 0 and (first_strong == "rtl" or rtl_count >= ltr_count)


def _find_visible_bounds(
    tokens: list[tuple[str, str]]
) -> tuple[int | None, int | None]:
    first_vis: int | None = None
    last_vis: int | None = None
    for idx, (kind, raw) in enumerate(tokens):
        if kind == "escape":
            if first_vis is None:
                first_vis = idx
            last_vis = idx
        elif kind == "text" and BIDI_CONTROLS_RE.sub("", raw).strip():
            if first_vis is None:
                first_vis = idx
            last_vis = idx
    return first_vis, last_vis


def _split_horiz_ws(s: str) -> tuple[str, str, str]:
    """Split ``s`` into ``(leading_ws, core, trailing_ws)``."""
    lead_len = len(s) - len(s.lstrip(" \t"))
    lead = s[:lead_len]
    rest = s[lead_len:]
    core = rest.rstrip(" \t")
    trail = rest[len(core):]
    return lead, core, trail


def _fix_rtl_line(tokens: list[tuple[str, str]], ass: bool) -> list[tuple[str, str]]:
    """Fix misplaced punctuation and boundary RLM anchoring on one RTL line."""
    if not _line_is_rtl(tokens, ass):
        return tokens

    first_vis, last_vis = _find_visible_bounds(tokens)
    if first_vis is None or last_vis is None:
        return tokens

    result = list(tokens)

    # Strip stray outer RLM from whitespace-only text tokens outside visible bounds.
    for i in range(0, first_vis):
        if result[i][0] == "text" and RLM in result[i][1]:
            result[i] = ("text", result[i][1].replace(RLM, ""))
    for i in range(last_vis + 1, len(result)):
        if result[i][0] == "text" and RLM in result[i][1]:
            result[i] = ("text", result[i][1].replace(RLM, ""))

    single_token = first_vis == last_vis

    # Extract editable boundary strings while preserving horizontal whitespace
    # and any outer RLE/LRE ... PDF wrapper.
    outer_open = ""
    outer_close = ""

    if single_token:
        kind, raw = result[first_vis]
        if kind != "text":
            return result
        lead_ws, core, trail_ws = _split_horiz_ws(raw)
        if core.startswith((RLE, LRE)) and core.endswith(PDF) and len(core) >= 2:
            outer_open = core[0]
            outer_close = PDF
            core = core[1:-1]
        core = core.lstrip(RLM).rstrip(RLM)
        start_core = core
        end_core = core
    else:
        f_kind, f_raw = result[first_vis]
        l_kind, l_raw = result[last_vis]
        if f_kind == "text":
            f_lead_ws, f_core, f_trail_ws = _split_horiz_ws(f_raw)
        else:
            f_lead_ws, f_core, f_trail_ws = "", "", ""
        if l_kind == "text":
            l_lead_ws, l_core, l_trail_ws = _split_horiz_ws(l_raw)
        else:
            l_lead_ws, l_core, l_trail_ws = "", "", ""

        if f_kind == "text" and l_kind == "text":
            if f_core.startswith((RLE, LRE)) and l_core.endswith(PDF):
                outer_open = f_core[0]
                outer_close = PDF
                f_core = f_core[1:]
                l_core = l_core[:-1]
        if f_kind == "text":
            f_core = f_core.lstrip(RLM)
        if l_kind == "text":
            l_core = l_core.rstrip(RLM)
        start_core = f_core
        end_core = l_core

    # Check optional leading dialogue dash (- , – , — ) and misplaced leading
    # sentence/clause-ending punctuation (never moving leading ... / …).
    dash_prefix = ""
    rest_start = start_core
    if rest_start:
        m_dash = _LEADING_DASH_RE.match(rest_start)
        if m_dash and (len(rest_start) > m_dash.end() or not single_token):
            dash_prefix = m_dash.group(1)
            rest_start = rest_start[m_dash.end():]

    if rest_start and not rest_start.startswith(("...", "…")):
        m_punct = _LEADING_TERMINAL_PUNCT_RE.match(rest_start)
        if m_punct and "..." not in m_punct.group(1):
            moved = m_punct.group(1)
            after_punct = rest_start[m_punct.end():].lstrip(" \t")
            has_remaining_text = bool(after_punct) or not single_token
            already_has_end_punct = bool(end_core) and end_core[-1] in _TERMINAL_PUNCT_CHARS
            if has_remaining_text and not already_has_end_punct:
                rest_start = after_punct
                if single_token:
                    end_core = rest_start + moved
                    rest_start = end_core
                else:
                    end_core = end_core + moved

    new_start = dash_prefix + rest_start
    if single_token:
        new_body = new_start
        if new_body:
            first_ch = new_body[0]
            last_ch = new_body[-1]
            if unicodedata.bidirectional(first_ch) not in ("R", "AL"):
                new_body = RLM + new_body
            if unicodedata.bidirectional(last_ch) not in ("R", "AL"):
                new_body = new_body + RLM
        result[first_vis] = ("text", f"{lead_ws}{outer_open}{new_body}{outer_close}{trail_ws}")
    else:
        f_kind, _f_raw = result[first_vis]
        l_kind, _l_raw = result[last_vis]
        if f_kind == "text":
            start_body = new_start
            if start_body and unicodedata.bidirectional(start_body[0]) not in ("R", "AL"):
                start_body = RLM + start_body
            trail_part = f_trail_ws if start_body else ""
            result[first_vis] = ("text", f"{f_lead_ws}{outer_open}{start_body}{trail_part}")
        else:
            result.insert(first_vis, ("text", RLM))
            last_vis += 1
        if l_kind == "text":
            end_body = end_core
            if end_body and unicodedata.bidirectional(end_body[-1]) not in ("R", "AL"):
                end_body = end_body + RLM
            result[last_vis] = ("text", f"{l_lead_ws}{end_body}{outer_close}{l_trail_ws}")
        else:
            result.insert(last_vis + 1, ("text", RLM))

    return result


def fix_rtl_punctuation(
    text: str, fmt: SubtitleFormat = SubtitleFormat.SRT
) -> str:
    """Fix misplaced RTL punctuation and anchor boundary neutrals with RLM.

    Operates line-by-line, preserves ASS ``{...}`` blocks, ASS drawings,
    ``\\N``/``\\n``/``\\h``, and SRT/VTT HTML tags, leaves non-RTL lines
    untouched, and is strictly idempotent.
    """
    if not text:
        return text
    ass = _is_ass(fmt)
    segments, breaks = _split_line_tokens(text, fmt)
    fixed = [_fix_rtl_line(seg, ass) for seg in segments]
    return _join_line_tokens(fixed, breaks)


def _wrap_direction(text: str, fmt: SubtitleFormat, open_mark: str) -> str:
    if not text:
        return text
    segments, breaks = _split_line_tokens(text, fmt)
    wrapped: list[list[tuple[str, str]]] = []
    for seg in segments:
        first_vis, last_vis = _find_visible_bounds(seg)
        if first_vis is None or last_vis is None:
            wrapped.append(seg)
            continue

        tokens = list(seg)
        # Strip any stale outer RLE/LRE/PDF in tokens outside visible bounds.
        for i in range(0, first_vis):
            if tokens[i][0] == "text":
                cleaned = tokens[i][1].replace(RLE, "").replace(LRE, "")
                tokens[i] = ("text", cleaned)
        for i in range(last_vis + 1, len(tokens)):
            if tokens[i][0] == "text":
                cleaned = tokens[i][1].replace(PDF, "")
                tokens[i] = ("text", cleaned)

        if first_vis == last_vis:
            kind, raw = tokens[first_vis]
            if kind == "text":
                lead_ws, core, trail_ws = _split_horiz_ws(raw)
                core = core.lstrip(RLE + LRE).rstrip(PDF)
                tokens[first_vis] = ("text", f"{lead_ws}{open_mark}{core}{PDF}{trail_ws}")
            else:
                tokens[first_vis:first_vis + 1] = [
                    ("text", open_mark),
                    (kind, raw),
                    ("text", PDF),
                ]
        else:
            f_kind, f_raw = tokens[first_vis]
            l_kind, l_raw = tokens[last_vis]
            if f_kind == "text":
                lead_ws, core, trail_ws = _split_horiz_ws(f_raw)
                core = core.lstrip(RLE + LRE)
                tokens[first_vis] = ("text", f"{lead_ws}{open_mark}{core}{trail_ws}")
            else:
                tokens.insert(first_vis, ("text", open_mark))
                last_vis += 1
            if l_kind == "text":
                lead_ws, core, trail_ws = _split_horiz_ws(l_raw)
                core = core.rstrip(PDF)
                tokens[last_vis] = ("text", f"{lead_ws}{core}{PDF}{trail_ws}")
            else:
                tokens.insert(last_vis + 1, ("text", PDF))
        wrapped.append(tokens)
    return _join_line_tokens(wrapped, breaks)


def wrap_rtl(text: str, fmt: SubtitleFormat = SubtitleFormat.SRT) -> str:
    """Wrap each non-empty visible line with RLE (``\\u202b``)…PDF (``\\u202c``)."""
    return _wrap_direction(text, fmt, RLE)


def wrap_ltr(text: str, fmt: SubtitleFormat = SubtitleFormat.SRT) -> str:
    """Wrap each non-empty visible line with LRE (``\\u202a``)…PDF (``\\u202c``)."""
    return _wrap_direction(text, fmt, LRE)


def strip_bidi_controls(
    text: str, fmt: SubtitleFormat = SubtitleFormat.SRT
) -> str:
    """Remove Unicode BiDi control characters from visible text while preserving tags."""
    if not text or not BIDI_CONTROLS_RE.search(text):
        return text
    segments, breaks = _split_line_tokens(text, fmt)
    cleaned: list[list[tuple[str, str]]] = [
        [
            ("text", BIDI_CONTROLS_RE.sub("", raw)) if kind == "text" else (kind, raw)
            for kind, raw in seg
        ]
        for seg in segments
    ]
    return _join_line_tokens(cleaned, breaks)
