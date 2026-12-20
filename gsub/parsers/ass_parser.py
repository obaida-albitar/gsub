"""
ASS/SSA (Advanced SubStation Alpha) subtitle format parser.

ASS format is more complex than SRT, with sections for metadata, styles, and events.
"""

import logging
import re
from typing import List, Dict, Optional, Tuple
from gsub.models import (
    SubtitleEntry, SubtitleDocument, SubtitleFormat,
    TimeCode, ASSStyle, sanitize_ass_field,
)
from gsub.parsers.ass_tags import has_unbalanced_braces

logger = logging.getLogger(__name__)

# Fast-path digit lookup tables for standard H:MM:SS.cc ASS timecodes.
_ONE_DIGIT: Dict[str, int] = {str(i): i for i in range(10)}
_TWO_DIGITS: Dict[str, int] = {f'{i:02d}': i for i in range(100)}
_TWO_DIGITS_MS: Dict[str, int] = {f'{i:02d}': i * 10 for i in range(100)}
_KNOWN_SECTIONS = frozenset({
    '[script info]',
    '[aegisub project garbage]',
    '[v4+ styles]',
    '[v4 styles]',
    '[events]',
})
_BINARY_SECTIONS = frozenset({
    '[fonts]',
    '[graphics]',
})
_STANDARD_SECTIONS = _KNOWN_SECTIONS | _BINARY_SECTIONS | frozenset({
    '[aegisub extradata]',
})
_SECTION_HEADER_RE = re.compile(r'^\[[A-Za-z][A-Za-z0-9 +._-]*\]$')


class ASSParser:
    """Parser for ASS/SSA subtitle format."""

    # Regex for ASS timecode: H:MM:SS.cc (centiseconds)
    TIMECODE_PATTERN = re.compile(r'(\d+):(\d{2}):(\d{2})\.(\d{2})')

    @staticmethod
    def _compile_event_format(format_list: List[str]) -> Tuple[int, ...]:
        """Precompute column indices for an [Events] Format: declaration."""
        start_idx = -1
        end_idx = -1
        text_idx = -1
        style_idx = -1
        marginl_idx = -1
        marginr_idx = -1
        marginv_idx = -1
        layer_idx = -1
        name_idx = -1
        effect_idx = -1
        for i, field in enumerate(format_list):
            field_lower = field.lower()
            if field_lower == 'start':
                start_idx = i
            elif field_lower == 'end':
                end_idx = i
            elif field_lower == 'text':
                text_idx = i
            elif field_lower == 'style':
                style_idx = i
            elif field_lower == 'marginl':
                marginl_idx = i
            elif field_lower == 'marginr':
                marginr_idx = i
            elif field_lower == 'marginv':
                marginv_idx = i
            elif field_lower == 'layer':
                layer_idx = i
            elif field_lower == 'name':
                name_idx = i
            elif field_lower == 'effect':
                effect_idx = i
        return (
            len(format_list),
            start_idx,
            end_idx,
            text_idx,
            style_idx,
            marginl_idx,
            marginr_idx,
            marginv_idx,
            layer_idx,
            name_idx,
            effect_idx,
        )

    @classmethod
    def parse(cls, content: str, warnings: Optional[List[str]] = None) -> SubtitleDocument:
        """Parse ASS/SSA content into a SubtitleDocument.

        If ``warnings`` (a list) is provided, sanitization notes (e.g. invalid
        or clamped style values) are appended to it so callers can surface them
        to the user.
        """
        # Drop a leading UTF-8 BOM if a caller passed raw text, so the first
        # '[Script Info]' section header is detected correctly.
        if content and content[0] == '\ufeff':
            content = content[1:]
        if '\r' in content:
            content = content.replace('\r\n', '\n')
            if '\r' in content:
                content = content.replace('\r', '\n')
        lines = content.split('\n')

        document = SubtitleDocument(format=SubtitleFormat.ASS)
        entries = document.entries
        entries_append = entries.append
        start_idx = -1
        end_idx = -1
        text_idx = -1
        style_idx = -1
        marginl_idx = -1
        marginr_idx = -1
        marginv_idx = -1
        layer_idx = -1
        name_idx = -1
        effect_idx = -1
        expected_len = 0

        one_get = _ONE_DIGIT.get
        two_get = _TWO_DIGITS.get
        two_ms_get = _TWO_DIGITS_MS.get
        parse_tc_fallback = cls._parse_timecode
        entry_cls = SubtitleEntry
        tc_cls = TimeCode
        check_braces = has_unbalanced_braces
        has_warnings = warnings is not None
        known_sections = _KNOWN_SECTIONS

        current_section: Optional[str] = None
        current_section_raw: Optional[str] = None
        saw_v4_styles = False
        saw_v4_plus_styles = False
        style_format: List[str] = []

        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue

            first = line[0]
            # Section headers: restrict to valid ASS section syntax and, while
            # inside [Fonts]/[Graphics], require either a standard section name
            # or a lowercase letter/space (ASS uuencoding maps 6-bit values to
            # ASCII 33..96 which can start with '[' and end with ']' but never
            # contains lowercase letters or spaces).
            if first == '[' and line.endswith(']'):
                is_header = bool(_SECTION_HEADER_RE.match(line))
                if is_header and current_section in _BINARY_SECTIONS:
                    is_header = (
                        line.lower() in _STANDARD_SECTIONS
                        or any(ch.islower() or ch == ' ' for ch in line)
                    )
                if is_header:
                    current_section_raw = line
                    current_section = line.lower()
                    if current_section == '[v4 styles]':
                        saw_v4_styles = True
                    elif current_section == '[v4+ styles]':
                        saw_v4_plus_styles = True
                    elif current_section not in known_sections:
                        document.extra_sections.setdefault(current_section_raw, [])
                    continue

            # Unknown/raw sections ([Fonts], [Graphics], [Aegisub Extradata], etc.)
            # are preserved verbatim, including lines starting with ';'.
            if current_section is not None and current_section not in known_sections:
                document.extra_sections[current_section_raw].append(
                    raw_line.rstrip('\r\n')
                )
                continue

            if first == ';':
                # Comment line; preserve [Script Info] comments on re-save.
                if current_section == '[script info]':
                    document.script_info_comments.append(line)
                continue

            # Parse based on current section ([events] checked first as the
            # hot path for large subtitle files).
            if current_section == '[events]':
                is_dialogue = line.startswith('Dialogue:')
                is_comment = (not is_dialogue) and line.startswith('Comment:')
                if is_dialogue or is_comment:
                    content_str = (line[9:] if is_dialogue else line[8:]).strip()
                    parts = (
                        content_str.split(',', expected_len - 1)
                        if expected_len > 0
                        else content_str.split(',')
                    )
                    if len(parts) < expected_len:
                        if has_warnings:
                            warnings.append(
                                f"Dialogue line has missing/truncated fields (missing commas?): {line[:60]!r}..."
                            )
                        parts.extend([''] * (expected_len - len(parts)))

                    if start_idx >= 0:
                        s_raw = parts[start_idx]
                        if (
                            len(s_raw) == 10
                            and s_raw[1] == ':'
                            and s_raw[4] == ':'
                            and s_raw[7] == '.'
                        ):
                            h = one_get(s_raw[0])
                            m = two_get(s_raw[2:4])
                            s = two_get(s_raw[5:7])
                            ms = two_ms_get(s_raw[8:10])
                            if h is not None and m is not None and s is not None and ms is not None:
                                start_time = tc_cls(h, m, s, ms)
                            else:
                                start_time = parse_tc_fallback(s_raw.strip())
                        else:
                            start_time = parse_tc_fallback(s_raw.strip())
                    else:
                        start_time = None

                    if end_idx >= 0:
                        e_raw = parts[end_idx]
                        if (
                            len(e_raw) == 10
                            and e_raw[1] == ':'
                            and e_raw[4] == ':'
                            and e_raw[7] == '.'
                        ):
                            h = one_get(e_raw[0])
                            m = two_get(e_raw[2:4])
                            s = two_get(e_raw[5:7])
                            ms = two_ms_get(e_raw[8:10])
                            if h is not None and m is not None and s is not None and ms is not None:
                                end_time = tc_cls(h, m, s, ms)
                            else:
                                end_time = parse_tc_fallback(e_raw.strip())
                        else:
                            end_time = parse_tc_fallback(e_raw.strip())
                    else:
                        end_time = None

                    if text_idx >= 0:
                        text = parts[text_idx].strip()
                        if '\\N' in text:
                            text = text.replace('\\N', '\n')
                        if '\\n' in text:
                            text = text.replace('\\n', '\n')
                    else:
                        text = ""

                    idx = len(entries) + 1
                    if has_warnings and check_braces(text):
                        warnings.append(
                            f"Dialogue entry {idx}: unbalanced {{ }} in override tags"
                        )

                    if start_time is None or end_time is None:
                        if has_warnings:
                            warnings.append(
                                f"Dialogue line skipped (unparseable start or end time): {line[:60]!r}..."
                            )
                        logger.warning("Skipping ASS dialogue with missing start or end time: %s", line)
                        continue

                    style_val = parts[style_idx].strip() if style_idx >= 0 else None

                    if marginl_idx >= 0:
                        val = parts[marginl_idx]
                        if not val or val == '0':
                            margin_l = 0
                        else:
                            try:
                                margin_l = int(val)
                            except ValueError:
                                margin_l = 0
                    else:
                        margin_l = 0

                    if marginr_idx >= 0:
                        val = parts[marginr_idx]
                        if not val or val == '0':
                            margin_r = 0
                        else:
                            try:
                                margin_r = int(val)
                            except ValueError:
                                margin_r = 0
                    else:
                        margin_r = 0

                    if marginv_idx >= 0:
                        val = parts[marginv_idx]
                        if not val or val == '0':
                            margin_v = 0
                        else:
                            try:
                                margin_v = int(val)
                            except ValueError:
                                margin_v = 0
                    else:
                        margin_v = 0

                    if layer_idx >= 0:
                        val = parts[layer_idx]
                        if not val or val == '0':
                            layer = 0
                        else:
                            try:
                                layer = int(val)
                            except ValueError:
                                layer = 0
                    else:
                        layer = 0

                    if name_idx >= 0:
                        val = parts[name_idx]
                        actor = val.strip() if val else ""
                    else:
                        actor = ""

                    if effect_idx >= 0:
                        val = parts[effect_idx]
                        effect = val.strip() if val else ""
                    else:
                        effect = ""

                    entries_append(entry_cls(
                        index=idx,
                        start_time=start_time,
                        end_time=end_time,
                        text=text,
                        style=style_val,
                        margin_l=margin_l,
                        margin_r=margin_r,
                        margin_v=margin_v,
                        layer=layer,
                        actor=actor,
                        effect=effect,
                        is_comment=is_comment,
                    ))
                elif line.startswith('Format:'):
                    event_format = [f.strip() for f in line[7:].split(',')]
                    (
                        expected_len,
                        start_idx,
                        end_idx,
                        text_idx,
                        style_idx,
                        marginl_idx,
                        marginr_idx,
                        marginv_idx,
                        layer_idx,
                        name_idx,
                        effect_idx,
                    ) = cls._compile_event_format(event_format)

            elif current_section == '[script info]':
                cls._parse_script_info(line, document)

            elif current_section == '[aegisub project garbage]':
                cls._parse_aegisub_garbage(line, document)

            elif current_section == '[v4+ styles]' or current_section == '[v4 styles]':
                if line.startswith('Format:'):
                    style_format = [f.strip() for f in line[7:].split(',')]
                elif line.startswith('Style:'):
                    style = cls._parse_style(
                        line,
                        style_format,
                        warnings,
                        ssa_v4=(current_section == '[v4 styles]'),
                    )
                    if style:
                        document.styles.append(style)

        # Infer SSA format if [V4 Styles] was present without [V4+ Styles]
        # and ScriptType was not explicitly v4.00+.
        script_type_val = next(
            (v for k, v in document.metadata.items() if k.lower() == 'scripttype'),
            '',
        )
        if (
            saw_v4_styles
            and not saw_v4_plus_styles
            and script_type_val.strip().lower() != 'v4.00+'
        ):
            document.format = SubtitleFormat.SSA

        # Ensure at least one default style exists
        if not document.styles:
            document.styles.append(ASSStyle())

        # High-level diagnostics: file looks like ASS/SSA but has no subtitles.
        if not entries:
            looks_like_ass = any(
                line.strip().lower() in ('[script info]', '[v4+ styles]', '[v4 styles]')
                for line in lines
            )
            if looks_like_ass and warnings is not None:
                warnings.append("No [Events] section found — file has no subtitles")

        document.reindex()
        document.modified = False
        return document
    
    @classmethod
    def _parse_script_info(cls, line: str, document: SubtitleDocument):
        """Parse a line from the Script Info section."""
        if ':' in line:
            key, value = line.split(':', 1)
            key = key.strip()
            val = value.strip()
            document.metadata[key] = val
            if key not in document.script_info_order:
                document.script_info_order.append(key)
            if key.lower() == 'scripttype':
                stype = val.lower()
                if stype == 'v4.00':
                    document.format = SubtitleFormat.SSA
                elif stype == 'v4.00+':
                    document.format = SubtitleFormat.ASS

    @classmethod
    def _parse_aegisub_garbage(cls, line: str, document: SubtitleDocument):
        """Parse a line from the [Aegisub Project Garbage] section."""
        if ':' in line:
            key, value = line.split(':', 1)
            document.aegisub_project_garbage[key.strip()] = value.strip()
    
    @classmethod
    def _parse_style(cls, line: str, format_list: List[str],
                     warnings: Optional[List[str]] = None,
                     ssa_v4: bool = False) -> Optional[ASSStyle]:
        """Parse a Style line into a sanitized ASSStyle."""
        # Remove 'Style: ' prefix
        content = line[6:].strip()
        values = [v.strip() for v in content.split(',')]

        name = values[0] if values else 'Style'
        if len(values) < len(format_list):
            n = len(format_list) - len(values)
            if warnings is not None:
                warnings.append(
                    f"Style '{name}': missing {n} field(s) (commas?), padded with defaults"
                )
            # Pad trailing missing fields with empty strings so from_fields
            # falls back to its defaults instead of dropping the whole style.
            values = values + [''] * n

        # Collect raw values keyed by their format-field name (lower-cased),
        # then let ASSStyle.from_fields coerce + clamp them defensively.
        fields: Dict[str, str] = {}
        for i, field in enumerate(format_list):
            if i >= len(values):
                break
            fields[field.lower()] = values[i]

        try:
            return ASSStyle.from_fields(fields, warnings=warnings, ssa_v4=ssa_v4)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Failed to parse style line, skipping: %s (%s)", line, exc)
            return None
    
    @classmethod
    def _parse_dialogue(cls, line: str, format_list: List[str], index: int,
                        warnings: Optional[List[str]] = None) -> Optional[SubtitleEntry]:
        """Parse a Dialogue line."""
        return cls._parse_dialogue_fast(
            line, cls._compile_event_format(format_list), index, warnings
        )

    @classmethod
    def _parse_dialogue_fast(
        cls,
        line: str,
        compiled_format: Tuple[int, ...],
        index: int,
        warnings: Optional[List[str]] = None,
    ) -> Optional[SubtitleEntry]:
        """Parse a Dialogue line using precomputed [Events] column indices."""
        (
            expected_len,
            start_idx,
            end_idx,
            text_idx,
            style_idx,
            marginl_idx,
            marginr_idx,
            marginv_idx,
            layer_idx,
            name_idx,
            effect_idx,
        ) = compiled_format

        # Remove 'Dialogue:' or 'Comment:' prefix
        is_comment = line.startswith('Comment:')
        content = (line[8:] if is_comment else line[9:]).strip()

        # Split carefully - text may contain commas
        # Format typically: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
        parts = content.split(',', expected_len - 1) if expected_len > 0 else content.split(',')

        if len(parts) < expected_len:
            if warnings is not None:
                warnings.append(
                    f"Dialogue line has missing/truncated fields (missing commas?): {line[:60]!r}..."
                )
            # Pad trailing missing fields with empty strings so processing
            # continues; missing fields become defaults/empty.
            parts.extend([''] * (expected_len - len(parts)))

        start_time = cls._parse_timecode(parts[start_idx].strip()) if start_idx >= 0 else None
        end_time = cls._parse_timecode(parts[end_idx].strip()) if end_idx >= 0 else None

        if text_idx >= 0:
            text = parts[text_idx].strip()
            if '\\N' in text:
                text = text.replace('\\N', '\n')
            if '\\n' in text:
                text = text.replace('\\n', '\n')
        else:
            text = ""

        style = parts[style_idx].strip() if style_idx >= 0 else None

        if marginl_idx >= 0:
            val = parts[marginl_idx].strip()
            if not val or val == '0':
                margin_l = 0
            else:
                try:
                    margin_l = int(val)
                except ValueError:
                    margin_l = 0
        else:
            margin_l = 0

        if marginr_idx >= 0:
            val = parts[marginr_idx].strip()
            if not val or val == '0':
                margin_r = 0
            else:
                try:
                    margin_r = int(val)
                except ValueError:
                    margin_r = 0
        else:
            margin_r = 0

        if marginv_idx >= 0:
            val = parts[marginv_idx].strip()
            if not val or val == '0':
                margin_v = 0
            else:
                try:
                    margin_v = int(val)
                except ValueError:
                    margin_v = 0
        else:
            margin_v = 0

        if layer_idx >= 0:
            val = parts[layer_idx].strip()
            if not val or val == '0':
                layer = 0
            else:
                try:
                    layer = int(val)
                except ValueError:
                    layer = 0
        else:
            layer = 0

        actor = parts[name_idx].strip() if name_idx >= 0 else ""
        effect = parts[effect_idx].strip() if effect_idx >= 0 else ""

        # Detect malformed override blocks in the dialogue text.
        if warnings is not None and has_unbalanced_braces(text):
            warnings.append(
                f"Dialogue entry {index}: unbalanced {{ }} in override tags"
            )

        if start_time is None or end_time is None:
            if warnings is not None:
                warnings.append(
                    f"Dialogue line skipped (unparseable start or end time): {line[:60]!r}..."
                )
            logger.warning("Skipping ASS dialogue with missing start or end time: %s", line)
            return None

        return SubtitleEntry(
            index=index,
            start_time=start_time,
            end_time=end_time,
            text=text,
            style=style,
            margin_l=margin_l,
            margin_r=margin_r,
            margin_v=margin_v,
            layer=layer,
            actor=actor,
            effect=effect,
            is_comment=is_comment,
        )

    @classmethod
    def _parse_timecode(cls, timecode_str: str) -> Optional[TimeCode]:
        """Parse an ASS timecode string; return None if it doesn't match."""
        # Fast path for the common 10-character H:MM:SS.cc format.
        if (
            len(timecode_str) == 10
            and timecode_str[1] == ':'
            and timecode_str[4] == ':'
            and timecode_str[7] == '.'
        ):
            h = _ONE_DIGIT.get(timecode_str[0])
            m = _TWO_DIGITS.get(timecode_str[2:4])
            s = _TWO_DIGITS.get(timecode_str[5:7])
            ms = _TWO_DIGITS_MS.get(timecode_str[8:10])
            if h is not None and m is not None and s is not None and ms is not None:
                return TimeCode(h, m, s, ms)

        match = cls.TIMECODE_PATTERN.match(timecode_str)
        if match:
            hours = int(match.group(1))
            minutes = int(match.group(2))
            seconds = int(match.group(3))
            centiseconds = int(match.group(4))
            milliseconds = centiseconds * 10

            return TimeCode(hours, minutes, seconds, milliseconds)
        return None
    
    @classmethod
    def serialize(cls, document: SubtitleDocument) -> str:
        """Serialize a SubtitleDocument to ASS or SSA v4 format."""
        lines = []
        is_ssa = document.format == SubtitleFormat.SSA

        # [Script Info] section
        lines.append('[Script Info]')
        if document.script_info_comments:
            # Re-emit any original ';' comments verbatim without duplicating
            # the generator comment on every re-save.
            for comment in document.script_info_comments:
                lines.append(comment)
        else:
            lines.append('; Script generated by Gsub')

        # Common Script Info keys with reasonable defaults. Values already
        # present in document.metadata take precedence.
        defaults = {
            'Title': 'Untitled',
            'ScriptType': 'v4.00' if is_ssa else 'v4.00+',
            'WrapStyle': '0',
            'ScaledBorderAndShadow': 'yes',
            'YCbCr Matrix': 'None',
        }

        meta = document.metadata or {}
        meta_lower_keys = {k.lower(): k for k in meta}
        merged = {k: v for k, v in defaults.items() if k.lower() not in meta_lower_keys}
        merged.update(meta)
        st_key = meta_lower_keys.get('scripttype', 'ScriptType')
        if is_ssa:
            if merged.get(st_key, '').strip().lower() in ('', 'v4.00+'):
                merged[st_key] = 'v4.00'
        else:
            if merged.get(st_key, '').strip().lower() in ('', 'v4.00'):
                merged[st_key] = 'v4.00+'

        # Preserve the original [Script Info] key order; only then emit any
        # keys not seen in the source (defaults / newly added) deterministically.
        emitted = set()
        for key in document.script_info_order:
            if key in merged and key not in emitted:
                lines.append(f"{key}: {merged[key]}")
                emitted.add(key)

        for key in sorted(k for k in merged.keys() if k not in emitted):
            lines.append(f"{key}: {merged[key]}")

        lines.append('')

        # [Aegisub Project Garbage] section (optional)
        if document.aegisub_project_garbage:
            lines.append('[Aegisub Project Garbage]')
            # Preserve the original key order (dict keeps insertion order).
            for key, value in document.aegisub_project_garbage.items():
                lines.append(f"{key}: {value}")
            lines.append('')

        # Styles section ([V4 Styles] for SSA, [V4+ Styles] for ASS)
        if is_ssa:
            lines.append('[V4 Styles]')
            lines.append(
                'Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, '
                'TertiaryColour, BackColour, Bold, Italic, BorderStyle, Outline, Shadow, '
                'Alignment, MarginL, MarginR, MarginV, AlphaLevel, Encoding'
            )
            for style in document.styles:
                lines.append(style.to_ssa_string())
        else:
            lines.append('[V4+ Styles]')
            lines.append(
                'Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, '
                'OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, '
                'ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, '
                'Alignment, MarginL, MarginR, MarginV, Encoding'
            )
            for style in document.styles:
                lines.append(style.to_ass_string())

        lines.append('')

        # [Events] section
        lines.append('[Events]')
        if is_ssa:
            lines.append(
                'Format: Marked, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text'
            )
        else:
            lines.append(
                'Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text'
            )

        append = lines.append
        for entry in document.entries:
            text = entry.text
            if '\r' in text:
                text = text.replace('\r', '')
            if '\n' in text:
                text = text.replace('\n', '\\N')
            st = entry.start_time
            et = entry.end_time
            prefix = 'Comment' if entry.is_comment else 'Dialogue'
            first_col = 'Marked=0' if is_ssa else str(entry.layer)
            style_str = sanitize_ass_field(entry.style or 'Default')
            actor_str = sanitize_ass_field(entry.actor)
            effect_str = sanitize_ass_field(entry.effect)
            append(
                f'{prefix}: {first_col},'
                f'{st.hours}:{st.minutes:02d}:{st.seconds:02d}.{st.milliseconds // 10:02d},'
                f'{et.hours}:{et.minutes:02d}:{et.seconds:02d}.{et.milliseconds // 10:02d},'
                f'{style_str},{actor_str},'
                f'{entry.margin_l},{entry.margin_r},{entry.margin_v},{effect_str},{text}'
            )

        if document.extra_sections:
            for header, section_lines in document.extra_sections.items():
                lines.append('')
                lines.append(header)
                lines.extend(section_lines)

        lines.append('')
        return '\n'.join(lines)
