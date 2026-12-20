"""Pango glyph-coverage checks for ASS style fonts.

Kept out of the main window module so it can be imported and unit-tested
headlessly (Pango font maps work without a display).
"""

import gi

gi.require_version('Pango', '1.0')
gi.require_version('PangoCairo', '1.0')

from gi.repository import Pango, PangoCairo  # noqa: E402

from gsub.logger import get_logger  # noqa: E402
from gsub.models import ASSStyle, SubtitleDocument  # noqa: E402
from gsub.parsers.ass_tags import (  # noqa: E402
    BLOCK_PATTERN,
    parse_override_block,
)
from gsub.parsers.ass_validator import (  # noqa: E402
    CompatIssue,
    CompatSeverity,
)

logger = get_logger(__name__)

# The coverage-level enum is ``Pango.CoverageLevel`` in newer PyGObject and
# was exposed as ``Pango.Coverage`` in older bindings; NONE == 0 either way.
try:
    COVERAGE_NONE = Pango.CoverageLevel.NONE
except AttributeError:  # pragma: no cover - older PyGObject
    COVERAGE_NONE = Pango.Coverage.NONE

# Lazily-created shared font map / context (they rarely change).
_FONTMAP = None
_CONTEXT = None


def _fontmap_and_context():
    global _FONTMAP, _CONTEXT
    if _FONTMAP is None:
        _FONTMAP = PangoCairo.FontMap.get_default()
        _CONTEXT = _FONTMAP.create_context()
    return _FONTMAP, _CONTEXT


def _clean_ass_chunk(chunk: str) -> str:
    """Replace ASS line/space escapes in visible dialogue text."""
    if "\\" not in chunk:
        return chunk
    return chunk.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\u00a0")


def _iter_font_segments(
    text: str,
    base_style: ASSStyle,
    styles_by_name: dict[str, ASSStyle],
):
    """Yield ``(fontname, bold, italic, visible_chunk)`` segments for an entry."""
    cur_font = base_style.fontname
    cur_bold = bool(base_style.bold)
    cur_italic = bool(base_style.italic)

    if "{" not in text:
        clean = _clean_ass_chunk(text)
        if clean:
            yield cur_font, cur_bold, cur_italic, clean
        return

    drawing = False
    offset = 0
    for block in BLOCK_PATTERN.finditer(text):
        if not drawing and block.start() > offset:
            clean = _clean_ass_chunk(text[offset:block.start()])
            if clean:
                yield cur_font, cur_bold, cur_italic, clean
        body = block.group(1)
        if "\\" in body:
            for tag in parse_override_block(body):
                name = tag.name
                if name == "fn":
                    arg = tag.args[0].strip() if tag.args else ""
                    cur_font = arg if arg else base_style.fontname
                elif name == "b":
                    arg = tag.args[0].strip() if tag.args else ""
                    if not arg:
                        cur_bold = bool(base_style.bold)
                    elif arg == "0":
                        cur_bold = False
                    else:
                        cur_bold = True
                elif name == "i":
                    arg = tag.args[0].strip() if tag.args else ""
                    if not arg:
                        cur_italic = bool(base_style.italic)
                    elif arg == "0":
                        cur_italic = False
                    else:
                        cur_italic = True
                elif name == "r":
                    reset_name = tag.args[0].strip() if tag.args else ""
                    target = styles_by_name.get(reset_name, base_style) if reset_name else base_style
                    cur_font = target.fontname
                    cur_bold = bool(target.bold)
                    cur_italic = bool(target.italic)
                    drawing = False
                elif name == "p":
                    arg = tag.args[0].strip() if tag.args else ""
                    if not arg:
                        drawing = False
                    else:
                        try:
                            drawing = float(arg) >= 1
                        except ValueError:
                            pass
        offset = block.end()

    if not drawing and offset < len(text):
        clean = _clean_ass_chunk(text[offset:])
        if clean:
            yield cur_font, cur_bold, cur_italic, clean


def _build_font_description(fontname: str, bold: bool, italic: bool) -> Pango.FontDescription:
    desc = Pango.FontDescription()
    desc.set_family(fontname)
    if bold:
        desc.set_weight(Pango.Weight.BOLD)
    if italic:
        desc.set_style(Pango.Style.ITALIC)
    return desc


def collect_glyph_coverage_issues(
    document: SubtitleDocument,
    installed_fonts,
    sample_limit: int = 300,
) -> list:
    """Report characters an installed style font cannot render (INFO issues).

    Purely informational: a Pango failure for one style is logged and skipped
    so this check can never break document loading or the refresh cycle.
    """
    if not document.styles:
        return []

    installed = {f.casefold() for f in installed_fonts}
    fontmap, ctx = _fontmap_and_context()
    lang = Pango.Language.get_default()

    styles_by_name: dict[str, ASSStyle] = {}
    for s in document.styles:
        if s.name not in styles_by_name:
            styles_by_name[s.name] = s

    default_style = styles_by_name.get("Default", document.styles[0])

    # Collect visible text per (effective_style_name, fontname, bold, italic),
    # capping visible characters per bucket at sample_limit.
    buckets: dict[tuple[str, str, bool, bool], list[str]] = {}
    bucket_totals: dict[tuple[str, str, bool, bool], int] = {}

    for entry in document.entries:
        if getattr(entry, "is_comment", False):
            continue
        style_key = entry.style if entry.style else default_style.name
        base_style = styles_by_name.get(style_key, default_style)
        for fontname, bold, italic, chunk in _iter_font_segments(
            entry.text, base_style, styles_by_name
        ):
            if not fontname or fontname.casefold() not in installed:
                continue
            bkey = (base_style.name, fontname, bold, italic)
            cur_len = bucket_totals.get(bkey, 0)
            if cur_len >= sample_limit:
                continue
            need = sample_limit - cur_len
            piece = chunk[:need]
            buckets.setdefault(bkey, []).append(piece)
            bucket_totals[bkey] = cur_len + len(piece)

    issues = []
    # Preserve deterministic order: base styles in document order first, then overrides.
    for (style_name, fontname, bold, italic), parts in buckets.items():
        sample = "".join(parts)[:sample_limit]
        if not sample:
            continue
        try:
            desc = _build_font_description(fontname, bold, italic)
            font = fontmap.load_font(ctx, desc)
            if font is None:
                continue
            coverage = font.get_coverage(lang)
            missing = sorted({
                ch for ch in sample
                if ch not in ("\n", "\r") and coverage.get(ord(ch)) == COVERAGE_NONE
            })
        except Exception:
            logger.exception("Glyph coverage check failed for font '%s'", fontname)
            continue
        if missing:
            issues.append(CompatIssue(
                severity=CompatSeverity.INFO,
                code="font.glyph_missing",
                message=(
                    f"Style '{style_name}': font '{fontname}' "
                    f"lacks glyphs for: {''.join(missing)!r}"),
                location=f"Style '{style_name}'"))
    return issues
