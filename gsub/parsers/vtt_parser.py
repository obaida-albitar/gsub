"""
WebVTT (Web Video Text Tracks, .vtt) subtitle format parser and serializer.

WebVTT format structure:
WEBVTT

00:00:00.500 --> 00:00:02.000 align:start position:20%
First subtitle

00:02.500 --> 00:05.000
Second subtitle (MM:SS.mmm shorthand)
"""

import logging
import re
from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode

logger = logging.getLogger(__name__)

_ASS_ONLY_METADATA_KEYS = frozenset({
    "ScriptType",
    "WrapStyle",
    "ScaledBorderAndShadow",
    "YCbCr Matrix",
    "PlayResX",
    "PlayResY",
    "Original Script",
    "Collisions",
    "Timer",
})


class VTTParser:
    """Parser and serializer for WebVTT (.vtt) subtitle format."""

    # Matches HH:MM:SS.mmm --> HH:MM:SS.mmm [settings] or MM:SS.mmm --> MM:SS.mmm [settings]
    TIMECODE_PATTERN = re.compile(
        r'^\s*(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})\s*-->\s*'
        r'(?:(\d+):)?(\d{2}):(\d{2})\.(\d{3})(?:\s+(.*?))?\s*$'
    )

    @classmethod
    def parse(cls, content: str) -> SubtitleDocument:
        """Parse WebVTT content into a SubtitleDocument."""
        document = SubtitleDocument(format=SubtitleFormat.VTT)

        if not content:
            return document

        # Strip UTF-8 BOM if present and normalize line endings.
        if content[0] == '\ufeff':
            content = content[1:]
        content = content.replace('\r\n', '\n').replace('\r', '\n')

        raw_blocks = re.split(r'\n(?:[ \t]*\n)+', content.strip())
        if not raw_blocks:
            return document

        # Parse optional WEBVTT header block.
        start_idx = 0
        first_lines = raw_blocks[0].split('\n')
        first_line = first_lines[0].strip() if first_lines else ""
        if first_line.startswith('WEBVTT'):
            start_idx = 1
            header_rest = first_line[6:].strip()
            if header_rest:
                document.metadata['VTTHeader'] = header_rest
            for hdr_line in first_lines[1:]:
                if ':' in hdr_line:
                    k, v = hdr_line.split(':', 1)
                    k = k.strip()
                    if k:
                        document.metadata[k] = v.strip()

        for block in raw_blocks[start_idx:]:
            stripped_block = block.strip()
            if not stripped_block:
                continue

            lines = block.split('\n')
            while lines and not lines[0].strip():
                lines.pop(0)
            if not lines:
                continue
            head = lines[0].strip()

            # Preserve NOTE / STYLE / REGION blocks in extra_sections.
            if head == 'NOTE' or head.startswith(('NOTE ', 'NOTE\t')):
                first_rest = head[4:].lstrip(' \t')
                remaining = lines[1:]
                if first_rest and remaining:
                    note_body = '\n'.join([first_rest, *remaining])
                elif first_rest:
                    note_body = first_rest
                elif remaining:
                    note_body = '\n'.join(remaining).lstrip('\n')
                else:
                    note_body = ''
                document.extra_sections.setdefault('NOTE', []).append(note_body)
                continue
            if head == 'STYLE' or head.startswith(('STYLE ', 'STYLE\t')):
                style_body = '\n'.join(lines[1:]).strip('\n')
                document.extra_sections.setdefault('STYLE', []).append(style_body)
                continue
            if head == 'REGION' or head.startswith(('REGION ', 'REGION\t')):
                region_body = '\n'.join(lines[1:]).strip('\n')
                document.extra_sections.setdefault('REGION', []).append(region_body)
                continue

            # Find the timestamp line (either lines[0] or lines[1] after an identifier).
            identifier = ""
            tc_line_idx = -1
            for i, candidate in enumerate(lines[:2]):
                if '-->' in candidate:
                    tc_line_idx = i
                    if i == 1:
                        identifier = lines[0].strip()
                    break

            if tc_line_idx < 0:
                logger.warning("Skipping WebVTT block without cue timing: %r", block)
                continue

            match = cls.TIMECODE_PATTERN.match(lines[tc_line_idx])
            if not match:
                logger.warning("Skipping WebVTT block with invalid timecode: %s", lines[tc_line_idx])
                continue

            start_time = TimeCode(
                hours=int(match.group(1)) if match.group(1) is not None else 0,
                minutes=int(match.group(2)),
                seconds=int(match.group(3)),
                milliseconds=int(match.group(4)),
            )
            end_time = TimeCode(
                hours=int(match.group(5)) if match.group(5) is not None else 0,
                minutes=int(match.group(6)),
                seconds=int(match.group(7)),
                milliseconds=int(match.group(8)),
            )
            cue_settings = (match.group(9) or "").strip()
            text = '\n'.join(lines[tc_line_idx + 1:])

            entry = SubtitleEntry(
                index=len(document.entries) + 1,
                start_time=start_time,
                end_time=end_time,
                text=text,
                cue_settings=cue_settings,
                identifier=identifier,
            )
            document.entries.append(entry)

        document.reindex()
        document.modified = False
        return document

    @staticmethod
    def _format_timecode(tc: TimeCode) -> str:
        """Format TimeCode as HH:MM:SS.mmm (WebVTT)."""
        return f"{tc.hours:02d}:{tc.minutes:02d}:{tc.seconds:02d}.{tc.milliseconds:03d}"

    @classmethod
    def serialize(cls, document: SubtitleDocument) -> str:
        """Serialize a SubtitleDocument to WebVTT format."""
        lines = []

        header_title = (document.metadata or {}).get('VTTHeader', '').strip()
        lines.append(f"WEBVTT {header_title}" if header_title else "WEBVTT")

        for key, value in (document.metadata or {}).items():
            if key == 'VTTHeader' or key in _ASS_ONLY_METADATA_KEYS:
                continue
            lines.append(f"{key}: {value}")
        lines.append('')

        extra = document.extra_sections or {}
        for section_name in ('REGION', 'STYLE', 'NOTE'):
            for body in extra.get(section_name, []):
                if body:
                    if section_name == 'NOTE' and '\n' not in body:
                        lines.append(f"NOTE {body}")
                    else:
                        lines.append(section_name)
                        lines.append(body)
                else:
                    lines.append(section_name)
                lines.append('')

        for entry in document.entries:
            if entry.identifier:
                ident = re.sub(r'[\r\n]+', ' ', entry.identifier)
                ident = re.sub(r'-{2,}>', '->', ident).strip()
                if ident:
                    lines.append(ident)
            start_str = cls._format_timecode(entry.start_time)
            end_str = cls._format_timecode(entry.end_time)
            if entry.cue_settings:
                lines.append(f"{start_str} --> {end_str} {entry.cue_settings}")
            else:
                lines.append(f"{start_str} --> {end_str}")
            cue_text = (entry.text or "").replace('\r\n', '\n').replace('\r', '\n')
            cue_text = re.sub(r'\n(?:[ \t]*\n)+', '\n', cue_text).strip('\n')
            if cue_text.strip():
                lines.append(cue_text)
            lines.append('')

        return '\n'.join(lines)
