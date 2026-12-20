"""Parser for ASS/SSA override tags found inside Dialogue text.

Handles override blocks like ``{\\pos(12,34)\\b1\\an5}`` and extracts
individual tags, positioning directives, and brace-balance information.
Also provides the inverse operation (:func:`serialize_override_tags`) so a
parsed block can be rebuilt byte-for-byte, plus display helpers that strip
or split off override blocks.
This module is pure Python (no GTK/GLib) so it can be unit-tested headlessly.
"""

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

RENDERER_DEPENDENT_TAGS: frozenset = frozenset({
    'iclip', 'org', 'p', 'pbo', 't', 'frx', 'fry', 'frz',
    'fr', 'fax', 'fay', 'fscx', 'fscy',
})

BLOCK_PATTERN = re.compile(r'\{([^{}]*)\}')

# Standard ASS override tag names. A segment's name is matched against these
# first because the generic pattern below cannot split a name from alphabetic
# arguments: "\\fnGeorgia" would greedy-match the whole name "fngeorgia"
# instead of tag "fn" with argument "Georgia" (same for style resets like
# "\\rDefault"). Longest-first alternation so "\\fscx100" prefers "fscx"
# over "fs".
_KNOWN_TAG_NAMES = frozenset({
    '1a', '1c', '2a', '2c', '3a', '3c', '4a', '4c', 'a', 'alpha', 'an', 'b',
    'be', 'blur', 'bord', 'c', 'clip', 'fax', 'fay', 'fe', 'fn', 'fr', 'frx',
    'fry', 'frz', 'fs', 'fscx', 'fscy', 'fsp', 'i', 'iclip', 'k', 'kf', 'ko',
    'kt', 'move', 'org', 'p', 'pbo', 'pos', 'q', 'r', 's', 'shad', 't', 'u',
    'wrapstyle', 'xbord', 'xshad', 'ybord', 'yshad', 'K',
})
_KNOWN_TAG_RE = re.compile(
    r'^(' + '|'.join(sorted(_KNOWN_TAG_NAMES, key=len, reverse=True)) + r')'
    r'(?:\((.*)\))?(.*)$',
    re.IGNORECASE,
)
# Generic fallback: an optional digit prefix 1-4 (colour/alpha tags like \3c)
# followed by letters only, so "\fs12" splits as name "fs" + args "12" rather
# than the single name "fs12".
_TAG_PATTERN = re.compile(r'^([1-4]?[a-zA-Z]+)(?:\((.*)\))?(.*)$')

# First-character prefix dispatch table for _KNOWN_TAG_NAMES (longest first),
# keyed on lowercased first character for case-insensitive dispatch.
_KNOWN_BY_FIRST: dict[str, Tuple[str, ...]] = {}
for _tag_name in sorted(_KNOWN_TAG_NAMES, key=lambda n: (-len(n), n)):
    _first = _tag_name[0].lower()
    _KNOWN_BY_FIRST[_first] = _KNOWN_BY_FIRST.get(_first, ()) + (_tag_name.lower(),)
# Deduplicate while preserving order (e.g. 'k' and 'K' both lowercase to 'k').
_KNOWN_BY_FIRST = {
    k: tuple(dict.fromkeys(v)) for k, v in _KNOWN_BY_FIRST.items()
}

_PAREN_RE = re.compile(r'[()]')


@dataclass
class OverrideTag:
    name: str
    args: List[str]
    raw: str
    block_index: int
    children: Optional[List['OverrideTag']] = None


def _parse_paren_args(arg_str: str) -> List[str]:
    """Split a parenthesized argument string on top-level commas and strip each item."""
    if not arg_str or not arg_str.strip():
        return []
    if ',' not in arg_str:
        return [arg_str.strip()]
    if '(' not in arg_str:
        return [a.strip() for a in arg_str.split(',')]
    parts: List[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(arg_str):
        if ch == '(':
            depth += 1
        elif ch == ')':
            if depth > 0:
                depth -= 1
        elif ch == ',' and depth == 0:
            parts.append(arg_str[start:i].strip())
            start = i + 1
    parts.append(arg_str[start:].strip())
    return parts


def _parse_t_children(args: List[str], block_index: int) -> List[OverrideTag]:
    """Parse direct nested override tags inside a ``\\t(...)`` tag's arguments."""
    children: List[OverrideTag] = []
    for arg in args:
        if '\\' in arg:
            _append_block_tags(arg, block_index, children, recursive=True, flatten=False)
    return children


def parse_tag_segment(
    segment: str,
    block_index: int = 0,
    *,
    recursive: bool = False,
) -> Optional[OverrideTag]:
    """Parse a single tag segment (the text after a ``\\``, e.g. ``fs12``).

    Known tag names are tried first so alphabetic arguments split correctly;
    the ``raw`` field preserves the original spelling byte-for-byte so parsed
    tags can be re-serialized without loss.
    """
    if not segment:
        return None

    # Newlines inside a segment interact subtly with regex '.' / '$'; delegate
    # that vanishingly rare case to the original regexes for exact parity.
    if '\n' in segment:
        match = _KNOWN_TAG_RE.match(segment) or _TAG_PATTERN.match(segment)
        if not match:
            return None
        raw_name = match.group(1)
        name = raw_name.lower()
        if not name:
            return None
        arg_str = match.group(2)
        if arg_str is not None:
            args = _parse_paren_args(arg_str)
        else:
            trailing = match.group(3) or ''
            args = [trailing] if trailing else []
        raw = '\\' + segment
        children = _parse_t_children(args, block_index) if (recursive and name == 't') else None
        return OverrideTag(name=name, args=args, raw=raw, block_index=block_index, children=children)

    # Fast path: case-insensitive longest-first prefix lookup among known ASS tag names.
    prefixes = _KNOWN_BY_FIRST.get(segment[0].lower())
    if prefixes is not None:
        seg_lower = segment.lower()
        for prefix in prefixes:
            if seg_lower.startswith(prefix):
                rest = segment[len(prefix):]
                if rest and rest[0] == '(':
                    close = rest.rfind(')')
                    if close != -1:
                        arg_str = rest[1:close]
                        args = _parse_paren_args(arg_str)
                        raw = '\\' + segment
                        children = (
                            _parse_t_children(args, block_index)
                            if (recursive and prefix == 't')
                            else None
                        )
                        return OverrideTag(
                            name=prefix,
                            args=args,
                            raw=raw,
                            block_index=block_index,
                            children=children,
                        )
                args = [rest] if rest else []
                return OverrideTag(
                    name=prefix,
                    args=args,
                    raw='\\' + segment,
                    block_index=block_index,
                )

    # Generic fallback for unknown or differently-cased tags (e.g. \fad, \FS12).
    match = _TAG_PATTERN.match(segment)
    if not match:
        return None
    raw_name = match.group(1)
    arg_str = match.group(2)
    if arg_str is not None:
        args = _parse_paren_args(arg_str)
    else:
        trailing = match.group(3) or ''
        args = [trailing] if trailing else []
    raw = '\\' + segment
    name = raw_name.lower()
    children = _parse_t_children(args, block_index) if (recursive and name == 't') else None
    return OverrideTag(name=name, args=args, raw=raw, block_index=block_index, children=children)


def _advance_paren_depth(part: str, depth: int) -> int:
    """Update parenthesis nesting depth across a backslash-free chunk."""
    open_idx = part.find('(')
    close_idx = part.find(')')
    if open_idx == -1:
        if close_idx != -1 and depth > 0:
            if part.find(')', close_idx + 1) == -1:
                return depth - 1
            depth -= part.count(')')
            return depth if depth > 0 else 0
        return depth
    if close_idx == -1:
        if part.find('(', open_idx + 1) == -1:
            return depth + 1
        return depth + part.count('(')
    # Both '(' and ')' appear in this chunk.
    if part.find('(', open_idx + 1) == -1 and part.find(')', close_idx + 1) == -1:
        if close_idx < open_idx:
            return (depth - 1 if depth > 0 else 0) + 1
        return depth
    for m in _PAREN_RE.finditer(part):
        if m.group() == '(':
            depth += 1
        elif depth > 0:
            depth -= 1
    return depth


def _split_segments(body: str) -> List[str]:
    """Split a block body on backslashes that are NOT inside parentheses.

    ``\\t(\\fs20,\\fs30,1)`` is one tag whose arguments contain backslashes;
    a plain ``split('\\\\')`` would tear it apart. Joining the result with
    ``'\\\\'`` always reproduces ``body`` exactly.
    """
    if '(' not in body:
        return body.split('\\')
    parts = body.split('\\')
    segments: List[str] = []
    append = segments.append
    depth = 0
    merge_start = -1
    for i, part in enumerate(parts):
        depth = _advance_paren_depth(part, depth)
        if merge_start == -1:
            if depth == 0:
                append(part)
            else:
                merge_start = i
        elif depth == 0:
            append('\\'.join(parts[merge_start:i + 1]))
            merge_start = -1
    if merge_start != -1:
        append('\\'.join(parts[merge_start:]))
    return segments


def _opaque_piece(raw: str, block_index: int) -> OverrideTag:
    """A block segment that is not a tag (comment text, doubled backslash...).

    Such pieces carry an empty name (so tag consumers skip them) and keep
    their original bytes for round-trip serialization.
    """
    return OverrideTag(name='', args=[], raw=raw, block_index=block_index)


def _parse_block(body: str, block_index: int, *, recursive: bool = False) -> List[OverrideTag]:
    """Parse a single override block body (without braces) into tags.

    Every backslash-separated segment yields a piece: real tags carry their
    lower-cased ``name``; anything else (text before the first backslash,
    doubled backslashes, unparseable segments) becomes an opaque piece with
    an empty name. Keeping all pieces makes
    ``serialize_override_tags(parse_override_block(body)) == body`` hold
    byte-for-byte for arbitrary content.
    """
    pieces: List[OverrideTag] = []
    segments = _split_segments(body)
    if segments[0]:
        # Content before the first backslash, e.g. a comment in "{note \fs12}".
        pieces.append(_opaque_piece(segments[0], block_index))
    for segment in segments[1:]:
        if not segment:
            # Doubled backslash; keep it so serialization round-trips.
            pieces.append(_opaque_piece('\\', block_index))
            continue
        tag = parse_tag_segment(segment, block_index, recursive=recursive)
        if tag is not None:
            pieces.append(tag)
        else:
            pieces.append(_opaque_piece('\\' + segment, block_index))
    return pieces


def _extend_descendants(out: List[OverrideTag], children: List[OverrideTag]) -> None:
    """Append nested child tags in pre-order without duplicating nodes."""
    for child in children:
        out.append(child)
        if child.children:
            _extend_descendants(out, child.children)


def _append_block_tags(
    body: str,
    block_index: int,
    out: List[OverrideTag],
    *,
    recursive: bool = False,
    flatten: bool = True,
) -> None:
    """Append only valid (non-opaque) tags from ``body`` to ``out``."""
    if '\\' not in body:
        return
    segments = _split_segments(body)
    append = out.append
    for segment in segments[1:]:
        if not segment:
            continue
        tag = parse_tag_segment(segment, block_index, recursive=recursive)
        if tag is not None:
            append(tag)
            if recursive and flatten and tag.children:
                _extend_descendants(out, tag.children)


def parse_override_block(body: str, *, recursive: bool = False) -> List[OverrideTag]:
    """Parse a block body keeping every piece (round-trip safe).

    Unlike :func:`extract_override_tags` this also returns opaque pieces
    (empty ``name``) so the body can be rebuilt exactly; used by the visual
    tag editor.
    """
    return _parse_block(body, 0, recursive=recursive)


def serialize_override_tags(tags: List[OverrideTag]) -> str:
    """Rebuild override-block content (without braces) from parsed tags.

    Each piece re-emits its ``raw`` form verbatim, so a parse -> serialize
    round-trip reproduces the original block content byte-for-byte —
    including digit-prefixed colour tags, ``\\t(...)``/``\\clip(...)``
    bodies, drawing commands and plain comment blocks.
    """
    return ''.join(tag.raw for tag in tags)


def extract_override_tags(text: str, recursive: bool = False) -> List[OverrideTag]:
    """Return all override tags found in ``{...}`` blocks within ``text``.

    When ``recursive=True``, nested override tags inside ``\\t(...)`` are
    also populated on ``tag.children`` and included in the returned list.
    """
    if '{' not in text:
        return []
    tags: List[OverrideTag] = []
    block_index = 0
    for match in BLOCK_PATTERN.finditer(text):
        _append_block_tags(match.group(1), block_index, tags, recursive=recursive)
        block_index += 1

    if not tags:
        remainder = text[text.index('{') + 1:]
        close = remainder.find('}')
        if close != -1:
            remainder = remainder[:close]
        _append_block_tags(remainder, 0, tags, recursive=recursive)
    return tags


def strip_override_blocks(text: str) -> str:
    """Remove ``{...}`` override blocks from ``text`` for display.

    Only complete blocks are removed; stray/unbalanced braces are ordinary
    text and are left alone.
    """
    if '{' not in text:
        return text
    return BLOCK_PATTERN.sub('', text)


def split_leading_block(text: str) -> Tuple[Optional[str], str]:
    """Split ``text`` into a leading ``{...}`` block and the rest.

    Only a block starting at position 0 counts; ``(None, text)`` is returned
    otherwise (including when the braces are unbalanced).
    """
    if not text or text[0] != '{':
        return None, text
    match = BLOCK_PATTERN.match(text)
    if not match:
        return None, text
    return match.group(0), text[match.end():]


def split_override_blocks(text: str) -> Tuple[str, List[Tuple[int, str]]]:
    """Split out every ``{...}`` block, wherever it sits.

    Returns ``(clean, anchors)`` where ``clean`` is the text without the
    blocks and ``anchors`` is an ordered list of ``(offset, body)`` pairs —
    the offset is the block's position within ``clean``. The block at
    offset 0 (if any) is the dialogue's leading block; every other block,
    line-start or mid-line, gets its own anchor. Splicing
    ``'{' + body + '}'`` back in at each offset, in list order, rebuilds
    ``text`` exactly; adjacent blocks share an offset and keep their order.

    As with :func:`strip_override_blocks`, only complete blocks are split
    out; stray/unbalanced braces are ordinary text and stay in ``clean``.
    """
    if '{' not in text:
        return text, []
    clean_parts: List[str] = []
    anchors: List[Tuple[int, str]] = []
    clean_len = 0
    last = 0
    for match in BLOCK_PATTERN.finditer(text):
        head = text[last:match.start()]
        if head:
            clean_parts.append(head)
            clean_len += len(head)
        anchors.append((clean_len, match.group(1)))
        last = match.end()
    clean_parts.append(text[last:])
    return ''.join(clean_parts), anchors


def has_unbalanced_braces(text: str) -> bool:
    """Return True if braces are unbalanced or a ``}`` precedes its ``{``."""
    find = text.find
    o = find('{')
    c = find('}')
    if o == -1:
        return c != -1
    if c == -1 or c < o:
        return True
    # Common fast-path: a single '{...}' block in the line.
    o = find('{', o + 1)
    if o == -1:
        return find('}', c + 1) != -1
    depth = 1
    while True:
        if o != -1 and (c == -1 or o < c):
            depth += 1
            o = find('{', o + 1)
        elif c != -1:
            depth -= 1
            if depth < 0:
                return True
            c = find('}', c + 1)
        else:
            return depth != 0


def get_positioning(text: str) -> Optional[dict]:
    """Return the first parseable positioning directive as a dict, or None.

    Malformed tags are skipped so a later valid directive is still found.
    """
    for tag in extract_override_tags(text):
        try:
            if tag.name == 'pos' and len(tag.args) >= 2:
                return {'kind': 'pos',
                        'x': float(tag.args[0]),
                        'y': float(tag.args[1])}
            if tag.name == 'move' and len(tag.args) >= 4:
                t1 = float(tag.args[4]) if len(tag.args) >= 5 else 0.0
                t2 = float(tag.args[5]) if len(tag.args) >= 6 else 0.0
                return {'kind': 'move',
                        'x1': float(tag.args[0]),
                        'y1': float(tag.args[1]),
                        'x2': float(tag.args[2]),
                        'y2': float(tag.args[3]),
                        't1': t1,
                        't2': t2}
            if tag.name == 'an' and tag.args:
                return {'kind': 'an', 'n': int(tag.args[0])}
            if tag.name == 'a' and tag.args:
                return {'kind': 'a', 'n': int(tag.args[0])}
        except (ValueError, IndexError):
            continue
    return None


def has_tag(text: str, name: str) -> bool:
    """Return True if any override tag matches ``name`` (case-insensitive)."""
    target = name.lower()
    return any(tag.name == target for tag in extract_override_tags(text))


def get_tag_arg(text: str, name: str) -> Optional[str]:
    """Return the first arg of the first matching tag, or None."""
    target = name.lower()
    for tag in extract_override_tags(text):
        if tag.name == target and tag.args:
            return tag.args[0]
    return None
