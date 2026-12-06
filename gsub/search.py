"""Literal subtitle search and undoable replacement, without changing markup.

Offsets refer to visible Unicode text. Each visible character keeps its source
span, so a match may cross an ASS override block or an SRT formatting tag while
replacement leaves every tag byte-for-byte intact.
"""

from dataclasses import dataclass
import html
import re
import unicodedata

from gsub.commands.command import CompositeCommand
from gsub.commands.subtitle_commands import EditTextCommand
from gsub.models import SubtitleFormat
from gsub.parsers.ass_tags import BLOCK_PATTERN, parse_override_block


_SRT_TAG = re.compile(
    r"</?(?:b|i|u|s|strike|font|span|ruby|rt)(?=[\s/>])"
    r"(?:[^>\"']|\"[^\"]*\"|'[^']*')*>", re.IGNORECASE,
)
_ENTITY = re.compile(r"&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);")
_SRT_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
_SRT_TOKEN = re.compile(
    r"(?P<br>(?i:<br\s*/?>))"
    r"|(?P<tag>(?i:</?(?:b|i|u|s|strike|font|span|ruby|rt)(?=[\s/>])"
    r"(?:[^>\"']|\"[^\"]*\"|'[^']*')*>))"
    r"|(?P<ent>&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);)"
)
_DRAWING_MAYBE_RE = re.compile(r"\\(?:[pP](?!os|bo)|[rR])")
_PAREN_GROUP_RE = re.compile(r"\([^()]*\)")
_TOP_DRAWING_TAG_RE = re.compile(r"\\(?:([pP])(?!os|bo)([^\\]*)|([rR])([a-zA-Z]?))")
_ASS_ESCAPE_RE = re.compile(r"\\[Nnh]")


@dataclass(frozen=True)
class SearchOptions:
    case_sensitive: bool = False
    whole_words: bool = False


@dataclass(frozen=True, slots=True)
class SearchMatch:
    position: int
    start: int
    end: int
    source_text: str
    visible_text: str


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
            offset = stop
            if whole_words and (
                (found and _is_word(text[found - 1])) or
                (stop < text_len and _is_word(text[stop]))
            ):
                continue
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
        offset = stop
        # Do not replace only half of a casefold expansion such as ß -> ss.
        if ((found and source_indices[found - 1] == source_indices[found]) or
                (stop < haystack_len and source_indices[stop - 1] == source_indices[stop])):
            continue
        start, end = source_indices[found], source_indices[stop - 1] + 1
        if whole_words and (
            (start and _is_word(text[start - 1])) or
            (end < text_len and _is_word(text[end]))
        ):
            continue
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


def find_matches(document, query, options=None, positions=None):
    """Find nonoverlapping literal matches in document order.

    ``positions=None`` searches every entry; an empty iterable searches none.
    Markup and drawing data are never matched. A partial match within an HTML
    entity expanding into several characters is excluded to protect its bytes.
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
    needle = query if case_sensitive else query.casefold()
    result = []
    result_append = result.append
    for position in positions:
        if not 0 <= position < entry_count:
            continue
        source = entries[position].text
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


def _encode_replacement(replacement, subtitle_format):
    replacement = replacement.replace("\r\n", "\n").replace("\r", "\n")
    if subtitle_format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
        if "{" in replacement or "}" in replacement:
            raise ValueError("ASS replacements cannot contain braces; use the formatting editor for tags.")
        # The model uses actual newlines; the ASS serializer encodes them as
        # \N on disk. Accept the familiar ASS text escapes in the single-line
        # replacement field as well as actual Unicode separators.
        return replacement.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", "\xa0")
    return html.escape(replacement, quote=False)


def replacement_visible_text(replacement, subtitle_format):
    """Text the replacement will display, for previews and match navigation."""
    return visible_text(_encode_replacement(replacement, subtitle_format), subtitle_format)


def build_replace_command(document, matches, replacement):
    """Build one undo step for one or many matches, or None for no changes.

    Reject stale previews rather than replacing text at outdated offsets. The
    caller executes the result through its normal CommandManager.
    """
    encoded = _encode_replacement(replacement, document.format)
    replacement_text = visible_text(encoded, document.format)
    grouped = {}
    count = 0
    for match in matches:
        if not 0 <= match.position < len(document.entries):
            raise ValueError("The subtitles changed. Refresh the search preview and try again.")
        source = document.entries[match.position].text
        if source != match.source_text:
            raise ValueError("The subtitles changed. Refresh the search preview and try again.")
        grouped.setdefault(match.position, []).append(match)
    commands = []
    for position, entry_matches in sorted(grouped.items()):
        source = document.entries[position].text
        text, spans = _visible_source(source, document.format)
        edits = []
        previous_end = -1
        for match in sorted(entry_matches, key=lambda m: m.start):
            if not 0 <= match.start < match.end <= len(text) or match.start < previous_end:
                raise ValueError("Search matches must be valid and nonoverlapping.")
            previous_end = match.end
            if text[match.start:match.end] == replacement_text:
                continue
            raw_spans = list(dict.fromkeys(spans[match.start:match.end]))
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
