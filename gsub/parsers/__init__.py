"""Subtitle format parsers."""

from typing import List, Optional, Tuple

from gsub.models import SubtitleDocument
from .srt_parser import SRTParser
from .ass_parser import ASSParser
from .vtt_parser import VTTParser

__all__ = ['SRTParser', 'ASSParser', 'VTTParser', 'parse_subtitle_document']


def parse_subtitle_document(
    content: str, ext: str, encoding: Optional[str] = None
) -> Tuple[Optional[SubtitleDocument], List[str]]:
    """Parse subtitle text into a document based on the file extension.

    Returns a ``(document, warnings)`` tuple. ``warnings`` is always a list:
    it is populated with sanitization notes for ASS/SSA input and is empty for
    SRT/VTT or unsupported extensions. For an unsupported extension the document
    is ``None`` so callers can surface an "unsupported format" message.

    This is kept free of any GTK/GIO dependencies so it can be unit-tested
    headlessly and reused by the file-opening flow.
    """
    warnings: List[str] = []
    ext = (ext or "").lower().lstrip('.')
    doc: Optional[SubtitleDocument] = None
    if ext == 'srt':
        doc = SRTParser.parse(content)
    elif ext == 'vtt':
        doc = VTTParser.parse(content)
    elif ext in ('ass', 'ssa'):
        doc = ASSParser.parse(content, warnings)
    if doc is not None and encoding:
        doc.encoding = encoding
    return doc, warnings
