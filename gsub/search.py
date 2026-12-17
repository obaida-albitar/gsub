"""Literal subtitle search and undoable replacement, without changing markup.

Offsets refer to visible Unicode text. Each visible character keeps its source
span, so a match may cross an ASS override block or an SRT formatting tag while
replacement leaves every tag byte-for-byte intact.
"""

from dataclasses import dataclass, field as dataclass_field
import html
import re
import unicodedata

from gsub.commands.bulk_style_commands import BulkEditStyleCommand
from gsub.commands.command import CompositeCommand
from gsub.commands.subtitle_commands import EditEntryMetadataCommand, EditTextCommand
from gsub.models import SubtitleFormat
from gsub.parsers.ass_tags import BLOCK_PATTERN, has_unbalanced_braces, parse_override_block
from gsub.text_operations import SRT_BREAK_RE, SRT_CONTAINER_TAGS, SRT_TAG_RE


SEARCH_FIELDS = ("visible", "raw", "style", "actor", "effect")
_SRT_TAG = SRT_TAG_RE
_ENTITY = re.compile(r"&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);")
_SRT_BREAK = SRT_BREAK_RE
_CONTAINER_ALT = "|".join(sorted(SRT_CONTAINER_TAGS, key=len, reverse=True))
_SRT_TOKEN = re.compile(
    r"(?P<br>(?i:<br\s*/?>))"
    rf"|(?P<tag>(?i:</?(?:{_CONTAINER_ALT})(?=[\s/>.])"
    r"(?:[^>\"']|\"[^\"]*\"|'[^']*')*>))"
    r"|(?P<ent>&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);)"
)
_DRAWING_MAYBE_RE = re.compile(r"\\(?:[pP](?!os|bo)|[rR])")
_PAREN_GROUP_RE = re.compile(r"\([^()]*\)")
_TOP_DRAWING_TAG_RE = re.compile(r"\\(?:([pP])(?!os|bo)([^\\]*)|([rR])([a-zA-Z]?))")
_ASS_ESCAPE_RE = re.compile(r"\\[Nnh]")
_REGEX_EXPAND_TOKEN_RE = re.compile(r"\\(\\|[1-9][0-9]?|g<[^>]*>|g|n)")
_ASS_VISIBLE_REGEX_EXPAND_TOKEN_RE = re.compile(r"\\(\\|[1-9][0-9]?|g<[^>]*>|g|[nNh])")
_ASS_BLOCK_REGEX_EXPAND_TOKEN_RE = re.compile(r"\\(\\|(?![1-4][cCaA])[1-9][0-9]?|g<[^>]*>|g)")
_ASS_RAW_REGEX_EXPAND_TOKEN_RE = re.compile(r"\\(\\|(?![1-4][cCaA])[1-9][0-9]?|g<[^>]*>|g|n)")


@dataclass(frozen=True)
class SearchOptions:
    case_sensitive: bool = False
    whole_words: bool = False
    regex: bool = False
    field: str = "visible"

    def __post_init__(self):
        if self.field not in SEARCH_FIELDS:
            raise ValueError(f"Unsupported search field: {self.field!r}")


@dataclass(frozen=True, slots=True)
class SearchMatch:
    position: int
    start: int
    end: int
    source_text: str
    visible_text: str
    field: str = "visible"
    groups: tuple[str, ...] = ()
    _regex_match: object = dataclass_field(default=None, repr=False, compare=False)


def _update_ass_drawing(body: str, drawing: bool) -> bool:
    """Track top-level \\p and \\r tags in an ASS override block body."""
    if not _DRAWING_MAYBE_RE.search(body):
        return drawing
    if "\n" not in body and "\\p(" not in body and "\\P(" not in body:
        # Collapse non-nested (...) groups (such as \pos(...) and \t(...))
        # to a non-numeric sentinel so nested backslashes inside parens are
        # ignored while malformed args like \p1(x) still fail int().
        collapsed = _PAREN_GROUP_RE.sub("\x00", body) if "(" in body else body
        if "(" not in collapsed:
            for match in _TOP_DRAWING_TAG_RE.finditer(collapsed):
                p_char = match.group(1)
                if p_char is not None:
                    arg = match.group(2)
                    if not arg:
                        continue
                    if p_char == "P" and ("a" <= arg[0] <= "z" or "A" <= arg[0] <= "Z"):
                        continue
                    try:
                        drawing = int(arg) != 0
                    except ValueError:
                        pass
                else:
                    if match.group(3) == "r" or not match.group(4):
                        drawing = False
            return drawing
    for tag in parse_override_block(body):
        if tag.name == "r":
            drawing = False
        elif tag.name == "p" and tag.args:
            try:
                drawing = int(tag.args[0]) != 0
            except ValueError:
                pass
    return drawing


def _ass_visible_text(text: str) -> str:
    """Return searchable ASS text without building per-character source spans."""
    if "{" not in text:
        if "\\" in text:
            return text.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\xa0")
        return text
    # Fast path for the common case: a single leading {...} override block.
    if text[0] == "{" and text.find("{", 1) == -1:
        close = text.find("}", 1)
        if close != -1:
            if _update_ass_drawing(text[1:close], False):
                return ""
            rest = text[close + 1:]
            if "\\" in rest:
                return rest.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\xa0")
            return rest
        if "\\" in text:
            return text.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\xa0")
        return text
    chunks = []
    drawing = False
    offset = 0
    for block in BLOCK_PATTERN.finditer(text):
        if not drawing and block.start() > offset:
            chunk = text[offset:block.start()]
            if "\\" in chunk:
                chunk = chunk.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\xa0")
            chunks.append(chunk)
        drawing = _update_ass_drawing(block.group(1), drawing)
        offset = block.end()
    if not drawing and offset < len(text):
        chunk = text[offset:]
        if "\\" in chunk:
            chunk = chunk.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\xa0")
        chunks.append(chunk)
    if not chunks:
        return ""
    return chunks[0] if len(chunks) == 1 else "".join(chunks)


def _srt_visible_text(text: str) -> str:
    """Return searchable SRT text without building per-character source spans."""
    if "<" not in text and "&" not in text:
        return text
    chunks = []
    offset = 0
    for match in _SRT_TOKEN.finditer(text):
        if match.start() > offset:
            chunks.append(text[offset:match.start()])
        kind = match.lastgroup
        if kind == "br":
            chunks.append("\n")
        elif kind == "ent":
            chunks.append(html.unescape(match.group()))
        offset = match.end()
    if offset < len(text):
        chunks.append(text[offset:])
    if not chunks:
        return ""
    return chunks[0] if len(chunks) == 1 else "".join(chunks)


def _append_ass_chunk(chunk, start_offset, characters, spans):
    if "\\" not in chunk:
        characters.append(chunk)
        spans.extend((i, i + 1) for i in range(start_offset, start_offset + len(chunk)))
        return
    local = 0
    for match in _ASS_ESCAPE_RE.finditer(chunk):
        if match.start() > local:
            characters.append(chunk[local:match.start()])
            spans.extend(
                (i, i + 1)
                for i in range(start_offset + local, start_offset + match.start())
            )
        characters.append("\xa0" if chunk[match.start() + 1] == "h" else "\n")
        spans.append((start_offset + match.start(), start_offset + match.end()))
        local = match.end()
    if local < len(chunk):
        characters.append(chunk[local:])
        spans.extend(
            (i, i + 1)
            for i in range(start_offset + local, start_offset + len(chunk))
        )


def _visible_source(text, subtitle_format):
    """Return visible text and one raw (start, end) span per character."""
    if subtitle_format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
        if "{" not in text:
            if "\\" not in text:
                return text, [(i, i + 1) for i in range(len(text))]
            characters = []
            spans = []
            _append_ass_chunk(text, 0, characters, spans)
            return "".join(characters), spans
        characters = []
        spans = []
        drawing = False
        offset = 0
        for block in BLOCK_PATTERN.finditer(text):
            if not drawing and block.start() > offset:
                _append_ass_chunk(text[offset:block.start()], offset, characters, spans)
            drawing = _update_ass_drawing(block.group(1), drawing)
            offset = block.end()
        if not drawing and offset < len(text):
            _append_ass_chunk(text[offset:], offset, characters, spans)
        return "".join(characters), spans

    if "<" not in text and "&" not in text:
        return text, [(i, i + 1) for i in range(len(text))]
    characters = []
    spans = []
    offset = 0
    for match in _SRT_TOKEN.finditer(text):
        if match.start() > offset:
            characters.append(text[offset:match.start()])
            spans.extend((i, i + 1) for i in range(offset, match.start()))
        kind = match.lastgroup
        if kind == "br":
            characters.append("\n")
            spans.append((match.start(), match.end()))
        elif kind == "ent":
            decoded = html.unescape(match.group())
            characters.append(decoded)
            spans.extend([(match.start(), match.end())] * len(decoded))
        offset = match.end()
    if offset < len(text):
        characters.append(text[offset:])
        spans.extend((i, i + 1) for i in range(offset, len(text)))
    return "".join(characters), spans


def visible_text(text, subtitle_format):
    """Return searchable text, excluding formatting and ASS drawing paths."""
    if subtitle_format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
        return _ass_visible_text(text)
    return _srt_visible_text(text)


def _is_word(character):
    return character == "_" or character.isalnum() or unicodedata.category(character).startswith("M")


def _match_offsets_prepared(text, haystack, needle, case_sensitive, whole_words):
    needle_len = len(needle)
    text_len = len(text)
    if case_sensitive or len(haystack) == text_len:
        # 1-to-1 character mapping (Unicode casefold never shrinks a code point).
        offset = 0
        while True:
            found = haystack.find(needle, offset)
            if found < 0:
                return
            stop = found + needle_len
            if whole_words and (
                (found and _is_word(text[found - 1])) or
                (stop < text_len and _is_word(text[stop]))
            ):
                offset = found + 1
                continue
            offset = stop
            yield found, stop
        return

    folded = [character.casefold() for character in text]
    source_indices = [i for i, piece in enumerate(folded) for _ in piece]
    haystack_len = len(haystack)
    offset = 0
    while True:
        found = haystack.find(needle, offset)
        if found < 0:
            return
        stop = found + needle_len
        # Do not replace only half of a casefold expansion such as ß -> ss.
        if ((found and source_indices[found - 1] == source_indices[found]) or
                (stop < haystack_len and source_indices[stop - 1] == source_indices[stop])):
            offset = found + 1
            continue
        start, end = source_indices[found], source_indices[stop - 1] + 1
        if whole_words and (
            (start and _is_word(text[start - 1])) or
            (end < text_len and _is_word(text[end]))
        ):
            offset = found + 1
            continue
        offset = stop
        yield start, end


def _match_offsets(text, query, options):
    if not query:
        return
    if options.case_sensitive:
        haystack, needle = text, query
    else:
        haystack, needle = text.casefold(), query.casefold()
    if needle not in haystack:
        return
    yield from _match_offsets_prepared(
        text, haystack, needle, options.case_sensitive, options.whole_words
    )


def _compile_regex(query: str, case_sensitive: bool) -> re.Pattern:
    flags = re.MULTILINE if case_sensitive else (re.MULTILINE | re.IGNORECASE)
    try:
        return re.compile(query, flags)
    except re.error as exc:
        raise ValueError(f"Invalid regular expression: {exc}") from exc


def _regex_offsets(text: str, pattern: re.Pattern, whole_words: bool):
    text_len = len(text)
    if not whole_words:
        for match in pattern.finditer(text):
            start, end = match.span()
            if start == end:
                continue
            yield start, end, match
        return
    pos = 0
    while pos <= text_len:
        match = pattern.search(text, pos)
        if match is None:
            return
        start, end = match.span()
        if start == end:
            pos = start + 1
            continue
        if (
            (start and _is_word(text[start - 1]))
            or (end < text_len and _is_word(text[end]))
        ):
            pos = start + 1
            continue
        pos = end
        yield start, end, match


def _field_value(entry, field_name: str) -> str:
    if field_name == "raw":
        return entry.text or ""
    if field_name == "style":
        return entry.style or ""
    if field_name == "actor":
        return entry.actor or ""
    if field_name == "effect":
        return entry.effect or ""
    return entry.text or ""


def find_matches(document, query, options=None, positions=None):
    """Find nonoverlapping matches in document order.

    ``positions=None`` searches every entry; an empty iterable searches none.
    Supports literal and regex search across ``visible``, ``raw``, ``style``,
    ``actor``, and ``effect`` fields.
    """
    options = options or SearchOptions()
    if not query:
        return []
    entries = document.entries
    entry_count = len(entries)
    positions = range(entry_count) if positions is None else sorted(set(positions))
    fmt = document.format
    is_ass = fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA)
    case_sensitive = options.case_sensitive
    whole_words = options.whole_words
    search_field = options.field
    compiled = _compile_regex(query, case_sensitive) if options.regex else None
    needle = query if case_sensitive else query.casefold()
    result = []
    result_append = result.append

    for position in positions:
        if not 0 <= position < entry_count:
            continue
        entry = entries[position]

        if search_field != "visible":
            source = _field_value(entry, search_field)
            if not source:
                continue
            if compiled is not None:
                for start, end, m in _regex_offsets(source, compiled, whole_words):
                    result_append(SearchMatch(
                        position, start, end, source, source,
                        field=search_field, groups=m.groups(), _regex_match=m,
                    ))
            else:
                haystack = source if case_sensitive else source.casefold()
                if needle not in haystack:
                    continue
                for start, end in _match_offsets_prepared(
                    source, haystack, needle, case_sensitive, whole_words
                ):
                    result_append(SearchMatch(
                        position, start, end, source, source, field=search_field,
                    ))
            continue

        source = entry.text
        if compiled is not None:
            text, spans = _visible_source(source, fmt)
            if not text:
                continue
            spans_len = len(spans)
            for start, end, m in _regex_offsets(text, compiled, whole_words):
                if not is_ass and "&" in source and (
                    (start and spans[start - 1] == spans[start])
                    or (end < spans_len and spans[end - 1] == spans[end])
                ):
                    continue
                result_append(SearchMatch(
                    position, start, end, source, text,
                    field="visible", groups=m.groups(), _regex_match=m,
                ))
            continue

        if is_ass:
            if source and source[0] == "{" and source.find("{", 1) == -1:
                close = source.find("}", 1)
                if close != -1:
                    rest = source[close + 1:]
                    if not rest:
                        continue
                    if len(rest) <= 256 and "\\" not in rest:
                        haystack = rest if case_sensitive else rest.casefold()
                        if needle not in haystack:
                            continue
                        if _update_ass_drawing(source[1:close], False):
                            continue
                        text = rest
                    else:
                        if _update_ass_drawing(source[1:close], False):
                            continue
                        text = (
                            rest.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\xa0")
                            if "\\" in rest else rest
                        )
                        if not text:
                            continue
                        haystack = text if case_sensitive else text.casefold()
                        if needle not in haystack:
                            continue
                else:
                    text = (
                        source.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\xa0")
                        if "\\" in source else source
                    )
                    if not text:
                        continue
                    haystack = text if case_sensitive else text.casefold()
                    if needle not in haystack:
                        continue
            else:
                text = _ass_visible_text(source)
                if not text:
                    continue
                haystack = text if case_sensitive else text.casefold()
                if needle not in haystack:
                    continue
            for start, end in _match_offsets_prepared(
                text, haystack, needle, case_sensitive, whole_words
            ):
                result_append(SearchMatch(position, start, end, source, text))
        else:
            text = _srt_visible_text(source)
            if not text:
                continue
            haystack = text if case_sensitive else text.casefold()
            if needle not in haystack:
                continue
            if "&" not in source:
                for start, end in _match_offsets_prepared(
                    text, haystack, needle, case_sensitive, whole_words
                ):
                    result_append(SearchMatch(position, start, end, source, text))
            else:
                _, spans = _visible_source(source, fmt)
                spans_len = len(spans)
                for start, end in _match_offsets_prepared(
                    text, haystack, needle, case_sensitive, whole_words
                ):
                    if ((start and spans[start - 1] == spans[start]) or
                            (end < spans_len and spans[end - 1] == spans[end])):
                        continue
                    result_append(SearchMatch(position, start, end, source, text))
    return result


def _expand_ass_visible_token(regex_match, tok) -> str:
    raw = tok.group(0)
    if raw == r"\N" or raw == r"\n":
        return "\n"
    if raw == r"\h":
        return "\xa0"
    return regex_match.expand(raw)


def _expand_match_replacement(
    match: SearchMatch,
    replacement: str,
    subtitle_format: SubtitleFormat,
    field_name: str,
) -> str:
    if match._regex_match is None:
        return replacement
    regex_match = match._regex_match
    is_ass = subtitle_format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
    try:
        if is_ass and field_name == "visible":
            if "{" not in replacement:
                return _ASS_VISIBLE_REGEX_EXPAND_TOKEN_RE.sub(
                    lambda tok: _expand_ass_visible_token(regex_match, tok),
                    replacement,
                )
            parts: list[str] = []
            offset = 0
            for block in BLOCK_PATTERN.finditer(replacement):
                if block.start() > offset:
                    parts.append(
                        _ASS_VISIBLE_REGEX_EXPAND_TOKEN_RE.sub(
                            lambda tok: _expand_ass_visible_token(regex_match, tok),
                            replacement[offset:block.start()],
                        )
                    )
                parts.append(
                    _ASS_BLOCK_REGEX_EXPAND_TOKEN_RE.sub(
                        lambda tok: regex_match.expand(tok.group(0)),
                        block.group(0),
                    )
                )
                offset = block.end()
            if offset < len(replacement):
                parts.append(
                    _ASS_VISIBLE_REGEX_EXPAND_TOKEN_RE.sub(
                        lambda tok: _expand_ass_visible_token(regex_match, tok),
                        replacement[offset:],
                    )
                )
            return "".join(parts)
        token_re = (
            _ASS_RAW_REGEX_EXPAND_TOKEN_RE
            if (is_ass and field_name == "raw")
            else _REGEX_EXPAND_TOKEN_RE
        )
        return token_re.sub(
            lambda tok: regex_match.expand(tok.group(0)),
            replacement,
        )
    except (re.error, IndexError) as exc:
        raise ValueError(f"Invalid replacement template: {exc}") from exc


def _encode_replacement(
    replacement,
    subtitle_format,
    *,
    field_name: str = "visible",
    expand_ass_escapes: bool = True,
):
    if field_name in ("style", "actor", "effect"):
        return replacement.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    replacement = replacement.replace("\r\n", "\n").replace("\r", "\n")
    if subtitle_format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
        if field_name == "raw":
            return replacement
        if ("{" in replacement or "}" in replacement) and has_unbalanced_braces(replacement):
            raise ValueError("ASS replacements cannot contain unbalanced braces.")
        if not expand_ass_escapes:
            return replacement
        # The model uses actual newlines; the ASS serializer encodes them as
        # \N on disk. Accept the familiar ASS text escapes in the single-line
        # replacement field as well as actual Unicode separators.
        return replacement.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\xa0")
    if field_name == "raw":
        return replacement
    return html.escape(replacement, quote=False)


def replacement_visible_text(replacement, subtitle_format, *, field_name: str = "visible", match: SearchMatch | None = None):
    """Text the replacement will display, for previews and match navigation."""
    is_regex = match is not None and match._regex_match is not None
    if is_regex:
        replacement = _expand_match_replacement(match, replacement, subtitle_format, field_name)
    encoded = _encode_replacement(
        replacement,
        subtitle_format,
        field_name=field_name,
        expand_ass_escapes=not is_regex,
    )
    if field_name != "visible":
        return encoded
    return visible_text(encoded, subtitle_format)


def build_replace_command(document, matches, replacement):
    """Build one undo step for one or many matches, or None for no changes.

    Reject stale previews rather than replacing text at outdated offsets. The
    caller executes the result through its normal CommandManager.
    """
    grouped = {}
    count = 0
    for match in matches:
        if not 0 <= match.position < len(document.entries):
            raise ValueError("The subtitles changed. Refresh the search preview and try again.")
        source = _field_value(document.entries[match.position], match.field)
        if source != match.source_text:
            raise ValueError("The subtitles changed. Refresh the search preview and try again.")
        grouped.setdefault((match.position, match.field), []).append(match)

    # Validate literal replacement upfront even if matches is empty.
    if not any(m._regex_match is not None for m in matches):
        sample_field = matches[0].field if matches else "visible"
        _encode_replacement(replacement, document.format, field_name=sample_field)

    commands = []
    for (position, field_name), entry_matches in sorted(grouped.items()):
        entry = document.entries[position]
        source = _field_value(entry, field_name)
        if field_name != "visible":
            edits = []
            previous_end = -1
            for match in sorted(entry_matches, key=lambda m: m.start):
                if not 0 <= match.start < match.end <= len(source) or match.start < previous_end:
                    raise ValueError("Search matches must be valid and nonoverlapping.")
                previous_end = match.end
                is_regex = match._regex_match is not None
                expanded = _expand_match_replacement(match, replacement, document.format, field_name)
                encoded = _encode_replacement(
                    expanded,
                    document.format,
                    field_name=field_name,
                    expand_ass_escapes=not is_regex,
                )
                if source[match.start:match.end] == encoded:
                    continue
                edits.append((match.start, match.end, encoded))
                count += 1
            updated = source
            for start, end, value in sorted(edits, reverse=True):
                updated = updated[:start] + value + updated[end:]
            if updated != source:
                if field_name == "raw":
                    if document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA) and has_unbalanced_braces(updated):
                        raise ValueError("Replacement would produce unbalanced ASS braces.")
                    commands.append(EditTextCommand(document, position, updated))
                elif field_name == "style":
                    commands.append(BulkEditStyleCommand(document, [position], updated))
                elif field_name == "actor":
                    commands.append(EditEntryMetadataCommand(document, position, actor=updated))
                elif field_name == "effect":
                    commands.append(EditEntryMetadataCommand(document, position, effect=updated))
            continue

        text, spans = _visible_source(source, document.format)
        edits = []
        previous_end = -1
        for match in sorted(entry_matches, key=lambda m: m.start):
            if not 0 <= match.start < match.end <= len(text) or match.start < previous_end:
                raise ValueError("Search matches must be valid and nonoverlapping.")
            previous_end = match.end
            is_regex = match._regex_match is not None
            expanded = _expand_match_replacement(match, replacement, document.format, field_name)
            encoded = _encode_replacement(
                expanded,
                document.format,
                field_name=field_name,
                expand_ass_escapes=not is_regex,
            )
            replacement_text = visible_text(encoded, document.format)
            raw_spans = list(dict.fromkeys(spans[match.start:match.end]))
            if text[match.start:match.end] == replacement_text and "{" not in encoded:
                if not (
                    document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
                    and _ASS_ESCAPE_RE.search(encoded)
                    and "".join(source[s:e] for s, e in raw_spans) != encoded
                ):
                    continue
            for i, (start, end) in enumerate(raw_spans):
                edits.append((start, end, encoded if i == 0 else ""))
            count += 1
        updated = source
        for start, end, value in sorted(edits, reverse=True):
            updated = updated[:start] + value + updated[end:]
        if updated != source:
            commands.append(EditTextCommand(document, position, updated))
    if not commands:
        return None
    return CompositeCommand(commands, f"Replace {count} match{'es' if count != 1 else ''}")
