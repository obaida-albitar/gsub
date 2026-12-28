"""
Subtitle format converter.

Converts between different subtitle formats (SRT, ASS, SSA, VTT).
"""

from __future__ import annotations

import copy
import html
import re

from gsub.models import ASSStyle, SubtitleDocument, SubtitleEntry, SubtitleFormat
from gsub.logger import get_logger
from gsub.parsers.ass_tags import parse_override_block
from gsub.parsers.ass_validator import _has_strong_rtl

logger = get_logger(__name__)

_NAMED_COLORS_BGR = {
    "white": "FFFFFF",
    "black": "000000",
    "red": "0000FF",
    "lime": "00FF00",
    "green": "008000",
    "blue": "FF0000",
    "yellow": "00FFFF",
    "cyan": "FFFF00",
    "aqua": "FFFF00",
    "magenta": "FF00FF",
    "fuchsia": "FF00FF",
    "orange": "00A5FF",
    "purple": "800080",
    "pink": "CBC0FF",
    "gray": "808080",
    "grey": "808080",
    "silver": "C0C0C0",
    "maroon": "000080",
    "olive": "008080",
    "teal": "808000",
    "navy": "800000",
    "brown": "2A2AA5",
}

_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_FONT_TAG_RE = re.compile(r"<(/?)font(?=\s|/?>)([^>]*)>", re.IGNORECASE)
_FONT_COLOR_ATTR_RE = re.compile(
    r"""color\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE
)
_FONT_SIZE_ATTR_RE = re.compile(
    r"""size\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE
)
_SIMPLE_HTML_TAG_RE = re.compile(r"<(/?)(b|i|u|s|strike)\b[^>]*>", re.IGNORECASE)
_VTT_ONLY_TAG_RE = re.compile(
    r"</?(?:c|v|lang|ruby|rt)\b[^>]*>|<\d{1,2}:\d{2}(?::\d{2})?\.\d{3}>",
    re.IGNORECASE,
)


def _html_color_to_ass_bgr(raw_color: str) -> str | None:
    """Convert an HTML hex or named color to ASS 6-digit BBGGRR string."""
    color = (raw_color or "").strip().lower()
    if not color:
        return None
    if color.startswith("#"):
        hex_part = color[1:]
        if len(hex_part) == 3 and all(c in "0123456789abcdef" for c in hex_part):
            hex_part = "".join(ch * 2 for ch in hex_part)
        if len(hex_part) == 6 and all(c in "0123456789abcdef" for c in hex_part):
            rr, gg, bb = hex_part[0:2], hex_part[2:4], hex_part[4:6]
            return f"{bb}{gg}{rr}".upper()
        return None
    return _NAMED_COLORS_BGR.get(color)


def srt_to_ass_text(text: str) -> str:
    """Convert SRT/WebVTT HTML formatting tags and entities to ASS overrides."""
    if not text:
        return ""

    result = _BR_RE.sub("\n", text)
    result = _VTT_ONLY_TAG_RE.sub("", result)

    def _replace_simple(match: re.Match) -> str:
        closing = bool(match.group(1))
        tag = match.group(2).lower()
        ass_tag = "s" if tag == "strike" else tag
        return f"{{\\{ass_tag}{'0' if closing else '1'}}}"

    result = _SIMPLE_HTML_TAG_RE.sub(_replace_simple, result)

    font_stack: list[dict[str, str]] = []

    def _replace_font_tag(match: re.Match) -> str:
        is_closing = bool(match.group(1))
        attrs = match.group(2) or ""
        if is_closing:
            if not font_stack:
                return ""
            closed = font_stack.pop()
            if not closed:
                return ""
            reset_parts: list[str] = []
            for key in closed:
                restored = None
                for frame in reversed(font_stack):
                    if key in frame:
                        restored = frame[key]
                        break
                if restored is not None:
                    reset_parts.append(f"\\{key}{restored}")
                else:
                    reset_parts.append(f"\\{key}")
            return f"{{{''.join(reset_parts)}}}"

        self_closing = attrs.rstrip().endswith("/")
        opened: dict[str, str] = {}
        parts: list[str] = []
        color_m = _FONT_COLOR_ATTR_RE.search(attrs)
        if color_m:
            raw_color = next((g for g in color_m.groups() if g is not None), "")
            bgr = _html_color_to_ass_bgr(raw_color)
            if bgr is not None:
                val = f"&H{bgr}&"
                opened["c"] = val
                parts.append(f"\\c{val}")
        size_m = _FONT_SIZE_ATTR_RE.search(attrs)
        if size_m:
            raw_size = next((g for g in size_m.groups() if g is not None), "").strip()
            if raw_size.isdigit() and int(raw_size) > 0:
                val = str(int(raw_size))
                opened["fs"] = val
                parts.append(f"\\fs{val}")
        if not self_closing:
            font_stack.append(opened)
        return f"{{{''.join(parts)}}}" if parts else ""

    result = _FONT_TAG_RE.sub(_replace_font_tag, result)
    return html.unescape(result)


class FormatConverter:
    """Converts subtitle documents between different formats."""

    @staticmethod
    def convert(document: SubtitleDocument, target_format: SubtitleFormat) -> SubtitleDocument:
        """
        Convert a subtitle document to a different format.

        Args:
            document: Source document
            target_format: Target format (SRT, ASS, SSA, or VTT)

        Returns:
            New SubtitleDocument in the target format
        """
        if document.format == target_format:
            logger.info(f"Document already in {target_format.value} format")
            return document

        logger.info(f"Converting from {document.format.value} to {target_format.value}")

        new_doc = SubtitleDocument(
            format=target_format,
            file_path=document.file_path,
            modified=True,
            encoding=document.encoding,
        )

        if target_format == SubtitleFormat.SRT:
            FormatConverter._convert_to_srt(document, new_doc)
        elif target_format == SubtitleFormat.VTT:
            FormatConverter._convert_to_vtt(document, new_doc)
        elif target_format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            FormatConverter._convert_to_ass(document, new_doc, target_format)

        return new_doc

    @staticmethod
    def _convert_to_srt(source: SubtitleDocument, target: SubtitleDocument):
        """Convert any format to SRT (strip ASS styling/drawings or VTT tags)."""
        is_ass = source.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        for entry in source.entries:
            if is_ass and entry.is_comment:
                continue
            if is_ass:
                clean_text, had_drawing = FormatConverter._extract_ass_visible_text(entry.text)
                if had_drawing and not clean_text.strip():
                    continue
            else:
                clean_text = _VTT_ONLY_TAG_RE.sub("", entry.text)
                clean_text = _BR_RE.sub("\n", clean_text)

            target.entries.append(SubtitleEntry(
                index=len(target.entries) + 1,
                start_time=copy.copy(entry.start_time),
                end_time=copy.copy(entry.end_time),
                text=clean_text,
            ))

        target.reindex()
        logger.info(f"Converted {len(target.entries)} entries to SRT")

    @staticmethod
    def _convert_to_vtt(source: SubtitleDocument, target: SubtitleDocument):
        """Convert any format to WebVTT."""
        is_ass = source.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        for entry in source.entries:
            if is_ass and entry.is_comment:
                continue
            if is_ass:
                clean_text, had_drawing = FormatConverter._extract_ass_visible_text(entry.text)
                if had_drawing and not clean_text.strip():
                    continue
            else:
                clean_text = _BR_RE.sub("\n", entry.text)

            target.entries.append(SubtitleEntry(
                index=len(target.entries) + 1,
                start_time=copy.copy(entry.start_time),
                end_time=copy.copy(entry.end_time),
                text=clean_text,
                cue_settings=entry.cue_settings,
                identifier=entry.identifier,
            ))

        target.reindex()
        logger.info(f"Converted {len(target.entries)} entries to VTT")

    @staticmethod
    def _convert_to_ass(
        source: SubtitleDocument,
        target: SubtitleDocument,
        target_format: SubtitleFormat,
    ):
        """Convert any format to ASS/SSA."""
        is_ass_source = source.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        script_type = "v4.00+" if target_format == SubtitleFormat.ASS else "v4.00"

        if is_ass_source:
            target.metadata = dict(source.metadata or {})
            target.metadata["ScriptType"] = script_type
            target.script_info_order = list(source.script_info_order)
            target.script_info_comments = list(source.script_info_comments)
            target.aegisub_project_garbage = dict(source.aegisub_project_garbage)
            target.extra_sections = copy.deepcopy(source.extra_sections)
            if source.styles:
                target.styles = [FormatConverter._copy_style(s) for s in source.styles]
            else:
                target.styles = [ASSStyle(name="Default")]

            for entry in source.entries:
                target.entries.append(SubtitleEntry(
                    index=entry.index,
                    start_time=copy.copy(entry.start_time),
                    end_time=copy.copy(entry.end_time),
                    text=entry.text,
                    style=entry.style or "Default",
                    margin_l=entry.margin_l,
                    margin_r=entry.margin_r,
                    margin_v=entry.margin_v,
                    layer=entry.layer,
                    actor=entry.actor,
                    effect=entry.effect,
                    is_comment=entry.is_comment,
                ))
        else:
            target.metadata = {
                "Title": "Converted Subtitle",
                "ScriptType": script_type,
                "WrapStyle": "0",
                "ScaledBorderAndShadow": "yes",
                "YCbCr Matrix": "None",
                "PlayResX": "1920",
                "PlayResY": "1080",
            }
            has_rtl = any(
                not entry.text.isascii() and _has_strong_rtl(entry.text)
                for entry in source.entries
            )
            default_style = ASSStyle(
                name="Default",
                fontname="Arial",
                fontsize=52,
                primary_color="&H00FFFFFF",
                secondary_color="&H000000FF",
                outline_color="&H00000000",
                back_color="&H80000000",
                bold=True,
                italic=False,
                underline=False,
                strikeout=False,
                scale_x=100,
                scale_y=100,
                spacing=0,
                angle=0,
                border_style=1,
                outline=2,
                shadow=1,
                alignment=2,
                margin_l=10,
                margin_r=10,
                margin_v=10,
                encoding=-1 if has_rtl else 1,
            )
            target.styles = [default_style]

            for entry in source.entries:
                target.entries.append(SubtitleEntry(
                    index=entry.index,
                    start_time=copy.copy(entry.start_time),
                    end_time=copy.copy(entry.end_time),
                    text=srt_to_ass_text(entry.text),
                    style=entry.style or "Default",
                    margin_l=getattr(entry, "margin_l", 0),
                    margin_r=getattr(entry, "margin_r", 0),
                    margin_v=getattr(entry, "margin_v", 0),
                    layer=getattr(entry, "layer", 0),
                    actor=getattr(entry, "actor", ""),
                    effect=getattr(entry, "effect", ""),
                    is_comment=getattr(entry, "is_comment", False),
                ))

        logger.info(f"Converted {len(target.entries)} entries to {target_format.value}")

    @staticmethod
    def _copy_style(style: ASSStyle) -> ASSStyle:
        """Create a deep copy of an ASS style."""
        return ASSStyle(
            name=style.name,
            fontname=style.fontname,
            fontsize=style.fontsize,
            primary_color=style.primary_color,
            secondary_color=style.secondary_color,
            outline_color=style.outline_color,
            back_color=style.back_color,
            bold=style.bold,
            italic=style.italic,
            underline=style.underline,
            strikeout=style.strikeout,
            scale_x=style.scale_x,
            scale_y=style.scale_y,
            spacing=style.spacing,
            angle=style.angle,
            border_style=style.border_style,
            outline=style.outline,
            shadow=style.shadow,
            alignment=style.alignment,
            margin_l=style.margin_l,
            margin_r=style.margin_r,
            margin_v=style.margin_v,
            encoding=style.encoding,
        )

    @staticmethod
    def _extract_ass_visible_text(text: str) -> tuple[str, bool]:
        """Strip ASS override blocks and vector drawing spans, returning (text, had_drawing)."""
        if not text:
            return "", False

        out: list[str] = []
        drawing = False
        had_drawing = False
        i = 0
        n = len(text)

        while i < n:
            if text[i] == "{":
                close = text.find("}", i + 1)
                if close == -1:
                    if not drawing:
                        out.append(text[i:])
                    break
                block = text[i + 1:close]
                for tag in parse_override_block(block):
                    if tag.name == "p":
                        if not tag.args or not tag.args[0].strip():
                            drawing = False
                        else:
                            try:
                                drawing = float(tag.args[0]) >= 1
                                if drawing:
                                    had_drawing = True
                            except ValueError:
                                pass
                    elif tag.name == "r":
                        drawing = False
                i = close + 1
            else:
                next_brace = text.find("{", i)
                if next_brace == -1:
                    chunk = text[i:]
                    i = n
                else:
                    chunk = text[i:next_brace]
                    i = next_brace
                if not drawing:
                    out.append(chunk)

        clean = "".join(out)
        if "\\N" in clean:
            clean = clean.replace("\\N", "\n")
        if "\\n" in clean:
            clean = clean.replace("\\n", "\n")
        if "\\h" in clean:
            clean = clean.replace("\\h", "\u00a0")
        return clean, had_drawing

    @staticmethod
    def _strip_ass_tags(text: str) -> str:
        """Remove ASS override tags, vector drawings, and escapes from text."""
        clean, _ = FormatConverter._extract_ass_visible_text(text)
        return clean
