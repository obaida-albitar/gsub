"""Formatting-aware markup protection, cue filtering, and RTL post-processing."""

from __future__ import annotations

from dataclasses import dataclass
import re

from gsub.bidi import fix_rtl_punctuation
from gsub.models import SubtitleFormat
from gsub.parsers.ass_tags import BLOCK_PATTERN, parse_override_block
from gsub.translation.models import is_rtl_language

_ASS_FORMATS = (SubtitleFormat.ASS, SubtitleFormat.SSA)

# SRT / WebVTT markup tags (HTML-style styling tags, <br>, WebVTT voice/class/lang
# tags, and inline WebVTT karaoke timestamps like <00:01:23.456>).
_SRT_VTT_TAG_RE = re.compile(
    r"<br\s*/?>"
    r"|</?(?:b|i|u|s|strike|font|span|ruby|rt|c|v|lang)(?=[\s/>.])"
    r"(?:[^>\"']|\"[^\"]*\"|'[^']*')*>"
    r"|<(?:[0-9]{2}:)?[0-9]{2}:[0-9]{2}\.[0-9]{3}>",
    re.IGNORECASE,
)

# Matches <t0/> and tolerant LLM/MT variants such as <t0 />, <t0>, <T0/>, <t0></t0>.
_PLACEHOLDER_RE = re.compile(
    r"<\s*/?\s*[tT]\s*(\d+)\s*(?:/\s*)?>(?:\s*</\s*[tT]\s*\1\s*>)?"
)


@dataclass(frozen=True)
class ProtectedText:
    """Subtitle text with formatting tokens isolated behind XML-safe placeholders."""

    text: str
    leading_blocks: str = ""
    trailing_blocks: str = ""
    tokens: tuple[str, ...] = ()
    had_markup: bool = False


def _update_ass_drawing(body: str, drawing: bool) -> tuple[bool, bool]:
    """Track ASS vector drawing mode (``\\p>=1``, ``\\p0``/``\\p``, ``\\r``)."""
    had_drawing = drawing
    if "\\" not in body:
        return drawing, had_drawing
    for tag in parse_override_block(body):
        if tag.name == "r":
            drawing = False
        elif tag.name == "p":
            if not tag.args or not tag.args[0].strip():
                drawing = False
            else:
                try:
                    drawing = int(float(tag.args[0].strip())) >= 1
                    had_drawing = had_drawing or drawing
                except ValueError:
                    pass
    return drawing, had_drawing


def _ass_visible_info(text: str) -> tuple[str, bool]:
    """Extract visible non-drawing text and whether any ``\\p>=1`` drawing occurred."""
    if "{" not in text:
        clean = (
            text.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\u00a0")
            if "\\" in text
            else text
        )
        return clean, False

    chunks: list[str] = []
    drawing = False
    had_drawing = False
    offset = 0
    for block in BLOCK_PATTERN.finditer(text):
        if not drawing and block.start() > offset:
            chunks.append(text[offset : block.start()])
        drawing, block_had_drawing = _update_ass_drawing(block.group(1), drawing)
        had_drawing = had_drawing or block_had_drawing
        offset = block.end()
    if not drawing and offset < len(text):
        chunks.append(text[offset:])
    clean = "".join(chunks)
    if "\\" in clean:
        clean = clean.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\u00a0")
    return clean, had_drawing


def is_translatable_cue(
    entry,
    fmt: SubtitleFormat,
    *,
    skip_comments: bool = True,
) -> tuple[bool, str]:
    """Return ``(True, "")`` if ``entry`` has translatable text, else ``(False, reason)``."""
    if skip_comments and getattr(entry, "is_comment", False):
        return False, "Comment line"

    text = getattr(entry, "text", "") or ""
    if not text or not text.strip():
        return False, "Empty subtitle"

    if fmt in _ASS_FORMATS:
        clean, had_drawing = _ass_visible_info(text)
        if not clean or not clean.strip():
            if had_drawing:
                return False, "ASS vector drawing"
            return False, "Tag-only subtitle"
        return True, ""

    if "<" in text:
        clean = _SRT_VTT_TAG_RE.sub("", text)
        if not clean or not clean.strip():
            return False, "Tag-only subtitle"
    return True, ""


def _split_ass_edge_blocks(text: str) -> tuple[str, str, str]:
    """Strip contiguous leading and trailing ASS ``{...}`` override blocks verbatim.

    A leading block that enters drawing mode (``\\p>=1``) is NOT stripped so
    the subsequent drawing commands stay coupled to it during protection.
    """
    n = len(text)
    lead_end = 0
    drawing = False
    while lead_end < n and text[lead_end] == "{":
        match = BLOCK_PATTERN.match(text, lead_end)
        if not match:
            break
        next_drawing, _ = _update_ass_drawing(match.group(1), drawing)
        if next_drawing:
            break
        drawing = next_drawing
        lead_end = match.end()

    leading = text[:lead_end]
    rest = text[lead_end:]
    if not rest or rest[-1] != "}":
        return leading, rest, ""

    # Scan all complete blocks in `rest` so we only peel trailing blocks that
    # are genuinely at the end and do not leave an active drawing run open.
    blocks = list(BLOCK_PATTERN.finditer(rest))
    if not blocks or blocks[-1].end() != len(rest):
        return leading, rest, ""

    # Track whether drawing mode is active just before each block.
    drawing_before: list[bool] = []
    cur_drawing = False
    for blk in blocks:
        drawing_before.append(cur_drawing)
        cur_drawing, _ = _update_ass_drawing(blk.group(1), cur_drawing)

    trail_start = len(rest)
    for idx in range(len(blocks) - 1, -1, -1):
        blk = blocks[idx]
        if blk.end() != trail_start:
            break
        # Do not peel a block that closes a drawing run (e.g. `{\p0}` at end).
        if drawing_before[idx]:
            break
        trail_start = blk.start()

    return leading, rest[:trail_start], rest[trail_start:]


def _protect_ass(text: str) -> ProtectedText:
    has_brace = "{" in text
    has_escape = (
        "\\" in text and (r"\N" in text or r"\n" in text or r"\h" in text)
    )
    if not has_brace and not has_escape:
        return ProtectedText(text=text, had_markup=False)

    leading, middle, trailing = _split_ass_edge_blocks(text) if has_brace else ("", text, "")

    out: list[str] = []
    tokens: list[str] = []
    pos = 0
    n = len(middle)
    drawing = False

    while pos < n:
        ch = middle[pos]
        if ch == "{":
            match = BLOCK_PATTERN.match(middle, pos)
            if match:
                next_drawing, _ = _update_ass_drawing(match.group(1), drawing)
                if next_drawing and not drawing:
                    # Capture entire drawing run ({\p1}...{\p0}) as one opaque token.
                    run_start = pos
                    pos = match.end()
                    drawing = True
                    while pos < n and drawing:
                        next_blk = BLOCK_PATTERN.search(middle, pos)
                        if next_blk is None:
                            pos = n
                            break
                        drawing, _ = _update_ass_drawing(next_blk.group(1), drawing)
                        pos = next_blk.end()
                    idx = len(tokens)
                    tokens.append(middle[run_start:pos])
                    out.append(f"<t{idx}/>")
                    continue
                drawing = next_drawing
                idx = len(tokens)
                tokens.append(match.group(0))
                out.append(f"<t{idx}/>")
                pos = match.end()
                continue

        if ch == "\\" and pos + 1 < n and middle[pos + 1] in ("N", "n", "h"):
            idx = len(tokens)
            tokens.append(middle[pos : pos + 2])
            out.append(f"<t{idx}/>")
            pos += 2
            continue

        # Advance to next potential special character.
        search_from = pos + 1 if ch in ("{", "\\") else pos
        next_brace = middle.find("{", search_from)
        next_bs = middle.find("\\", search_from)
        end = n
        if next_brace != -1:
            end = min(end, next_brace)
        if next_bs != -1:
            end = min(end, next_bs)
        out.append(middle[pos:end])
        pos = end

    had_markup = bool(leading or trailing or tokens)
    return ProtectedText(
        text="".join(out),
        leading_blocks=leading,
        trailing_blocks=trailing,
        tokens=tuple(tokens),
        had_markup=had_markup,
    )


def _protect_srt_vtt(text: str) -> ProtectedText:
    if "<" not in text:
        return ProtectedText(text=text, had_markup=False)

    tokens: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        idx = len(tokens)
        tokens.append(match.group(0))
        return f"<t{idx}/>"

    protected = _SRT_VTT_TAG_RE.sub(_replace, text)
    if not tokens:
        return ProtectedText(text=text, had_markup=False)
    return ProtectedText(
        text=protected,
        tokens=tuple(tokens),
        had_markup=True,
    )


def protect_markup(text: str, fmt: SubtitleFormat) -> ProtectedText:
    """Replace inline subtitle markup with XML-safe ``<tN/>`` placeholders.

    Plain text without tags takes a fast path with ``had_markup=False``.
    """
    if not text:
        return ProtectedText(text="", had_markup=False)
    if fmt in _ASS_FORMATS:
        return _protect_ass(text)
    return _protect_srt_vtt(text)


def restore_markup(translated: str, protected: ProtectedText) -> str:
    """Restore placeholders and leading/trailing ASS blocks onto ``translated``."""
    if not protected.had_markup:
        return translated

    restored = translated
    if protected.tokens and "<" in restored:
        tokens = protected.tokens
        count = len(tokens)

        def _restore_match(match: re.Match[str]) -> str:
            idx = int(match.group(1))
            if 0 <= idx < count:
                return tokens[idx]
            return match.group(0)

        restored = _PLACEHOLDER_RE.sub(_restore_match, restored)

    if protected.leading_blocks or protected.trailing_blocks:
        return f"{protected.leading_blocks}{restored}{protected.trailing_blocks}"
    return restored


def post_process_rtl(text: str, fmt: SubtitleFormat, target_lang: str) -> str:
    """Apply formatting-aware RTL punctuation polish when ``target_lang`` is RTL."""
    if not text or not is_rtl_language(target_lang):
        return text
    return fix_rtl_punctuation(text, fmt)
