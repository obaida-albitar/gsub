"""Robust text decoding for subtitle files.

Subtitle files arrive in many encodings: UTF-8 (with or without a BOM),
UTF-32 (LE/BE with BOM), UTF-16 (LE/BE with BOM), Windows-1256 (Arabic),
Windows-1251 (Cyrillic), Shift-JIS, GBK, Western ANSI/Windows-1252, etc.
Using a plain ``bytes.decode('utf-8')`` raises ``UnicodeDecodeError`` on
anything else and, for UTF-8-with-BOM files, leaves a BOM that breaks
section detection in the ASS parser.

:func:`detect_subtitle_encoding` and :func:`decode_subtitle_text` try decoders
in a sensible order and always return usable ``str`` text (falling back to
Windows-1252 with replacement characters) when auto-detecting, while supporting
strict explicit encoding overrides when requested.
"""

from __future__ import annotations

import codecs
from typing import Optional

# UTF-16 and UTF-32 decoders are only attempted automatically when an explicit
# BOM is present: decoding arbitrary bytes as UTF-16-LE/BE "succeeds" on almost
# any input but yields mojibake, which would mask legacy single-byte encodings.
# UTF-32 BOMs MUST be checked before UTF-16 BOMs because UTF-32-LE BOM
# (FF FE 00 00) starts with the UTF-16-LE BOM (FF FE).
_BOM_UTF8 = codecs.BOM_UTF8
_BOM_UTF32_LE = codecs.BOM_UTF32_LE
_BOM_UTF32_BE = codecs.BOM_UTF32_BE
_BOM_UTF16_LE = codecs.BOM_UTF16_LE
_BOM_UTF16_BE = codecs.BOM_UTF16_BE

_CN_EXCLUDED_PREFIXES = (
    "utf_16",
    "utf_32",
    "utf_7",
    "cp037",
    "cp273",
    "cp500",
    "cp875",
    "cp1026",
)


def _try_charset_normalizer_match(raw: bytes) -> tuple[str, str] | None:
    """Best-effort decode using charset-normalizer, returning (text, encoding)."""
    try:
        from charset_normalizer import from_bytes
    except ImportError:  # pragma: no cover - depends on environment
        return None
    try:
        results = from_bytes(raw)
    except Exception:  # pragma: no cover - defensive
        return None
    if not results:
        return None

    filtered = [
        match for match in results
        if not match.encoding.startswith(_CN_EXCLUDED_PREFIXES)
    ]
    if not filtered:
        return None

    best = filtered[0]

    # When Western single-byte text (e.g. French/Portuguese accents or smart
    # quotes) decodes cleanly as cp1252 and truly ties with Central/Eastern
    # European codepages like cp1250/cp1257 in charset-normalizer (no worse in
    # either coherence or chaos), prefer cp1252 to avoid silent character
    # corruption (e.g. ï -> ď) without overriding genuinely superior cp1250
    # detections (e.g. Polish/Czech/Hungarian).
    try:
        cp1252_text = raw.decode("cp1252")
    except UnicodeDecodeError:
        cp1252_text = None

    if cp1252_text is not None:
        for match in filtered:
            if (
                match.coherence >= best.coherence
                and match.chaos <= best.chaos
                and (match.encoding == "cp1252" or str(match) == cp1252_text)
            ):
                return cp1252_text, "cp1252"

    try:
        return str(best), best.encoding
    except Exception:  # pragma: no cover - defensive
        return None


def _try_charset_normalizer(raw: bytes) -> str | None:
    """Best-effort decode using charset-normalizer if it is installed."""
    matched = _try_charset_normalizer_match(raw)
    return matched[0] if matched is not None else None


def _decode_explicit(raw: bytes, encoding: str) -> str:
    """Decode *raw* strictly using an explicitly specified encoding."""
    if not raw:
        return ""
    enc = encoding.strip()
    norm = enc.lower().replace("_", "-")
    if norm in ("utf-8", "utf8") and raw.startswith(_BOM_UTF8):
        return raw[len(_BOM_UTF8):].decode("utf-8")
    if norm in ("utf-32-le", "utf32-le", "utf32le") and raw.startswith(_BOM_UTF32_LE):
        return raw[len(_BOM_UTF32_LE):].decode("utf-32-le")
    if norm in ("utf-32-be", "utf32-be", "utf32be") and raw.startswith(_BOM_UTF32_BE):
        return raw[len(_BOM_UTF32_BE):].decode("utf-32-be")
    if norm in ("utf-16-le", "utf16-le", "utf16le") and raw.startswith(_BOM_UTF16_LE):
        return raw[len(_BOM_UTF16_LE):].decode("utf-16-le")
    if norm in ("utf-16-be", "utf16-be", "utf16be") and raw.startswith(_BOM_UTF16_BE):
        return raw[len(_BOM_UTF16_BE):].decode("utf-16-be")
    return raw.decode(enc)


def detect_subtitle_encoding(raw: bytes) -> tuple[str, str]:
    """Detect encoding and decode raw subtitle bytes, returning ``(text, encoding)``.

    Detection order:
      1. UTF-8 with BOM.
      2. Strict UTF-8 without BOM.
      3. UTF-32-LE / UTF-32-BE BOM (checked before UTF-16!).
      4. UTF-16-LE / UTF-16-BE BOM.
      5. charset-normalizer (for Arabic/Cyrillic/CJK/ISO/cp1252).
      6. Strict Windows-1252 fallback.
      7. Windows-1252 with replacement characters (never raises).
    """
    if not raw:
        return "", "utf-8"

    # Step 1: UTF-8 with BOM.
    if raw[:3] == _BOM_UTF8:
        raw = raw[3:]
        try:
            return raw.decode("utf-8"), "utf-8-sig"
        except UnicodeDecodeError:
            pass

    # Step 2: UTF-8 without BOM (strict).
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass

    # Step 3: UTF-32 BOMs BEFORE UTF-16 BOMs (FF FE 00 00 starts with FF FE).
    if raw[:4] in (_BOM_UTF32_LE, _BOM_UTF32_BE):
        enc_name = "utf-32-le" if raw[:4] == _BOM_UTF32_LE else "utf-32-be"
        try:
            return raw.decode("utf-32"), enc_name
        except UnicodeDecodeError:
            pass

    # Step 4: UTF-16 BOMs.
    if raw[:2] in (_BOM_UTF16_LE, _BOM_UTF16_BE):
        enc_name = "utf-16-le" if raw[:2] == _BOM_UTF16_LE else "utf-16-be"
        try:
            return raw.decode("utf-16"), enc_name
        except UnicodeDecodeError:
            pass

    # Step 5: charset-normalizer BEFORE raw cp1252 so non-Western scripts
    # (Windows-1256 Arabic, Windows-1251 Cyrillic, Shift-JIS, GBK, etc.)
    # are detected accurately instead of turning into cp1252 mojibake.
    matched = _try_charset_normalizer_match(raw)
    if matched is not None:
        return matched

    # Step 6: Strict Windows-1252 fallback (e.g. very short strings or if
    # charset-normalizer is unavailable).
    try:
        return raw.decode("cp1252"), "cp1252"
    except UnicodeDecodeError:
        pass

    # Step 7: Last resort: never raise.
    return raw.decode("cp1252", errors="replace"), "cp1252"


def decode_subtitle_text(raw: bytes, encoding: Optional[str] = None) -> str:
    """Decode raw subtitle ``bytes`` into text.

    When ``encoding`` is explicitly provided (and not ``None`` or ``"auto"``),
    decodes strictly with that encoding (raising ``UnicodeDecodeError`` or
    ``LookupError`` on invalid input). Otherwise runs auto-detection via
    :func:`detect_subtitle_encoding`.
    """
    if encoding is not None and encoding.strip().lower() not in ("", "auto"):
        return _decode_explicit(raw, encoding)

    text, _ = detect_subtitle_encoding(raw)
    return text
