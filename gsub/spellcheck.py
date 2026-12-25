"""GTK-free spell checking backend and markup-aware word tokenizer.

Uses ``libenchant-2`` directly via :mod:`ctypes` so spell checking works on
both Linux desktops and the GNOME 50 Flatpak runtime (which ships
``libenchant-2.so.2``, ``enchant_hunspell.so``, and locale hunspell
dictionaries) with zero additional Python dependencies. Falls back cleanly to
a no-op backend when no library or dictionary is available.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import locale
import os
import re
from typing import Iterator, Optional
import unicodedata

from gsub.models import SubtitleFormat
from gsub.parsers.ass_tags import BLOCK_PATTERN
from gsub.preferences import _atomic_write_text, get_config_dir

_USER_DICT_FILENAME = "user_dictionary.txt"

_URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>{}\"']+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>\n]*>")
_HTML_ENTITY_RE = re.compile(r"&(?:#[0-9]+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);")
_ASS_ESCAPE_RE = re.compile(r"\\[Nnh]")
_ASS_BRACE_TAG_RE = re.compile(r"\{\\[^{}]*\}")
_BIDI_OR_ANCHOR_RE = re.compile(r"[\ufffc\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]+")

_ENCHANT_LIST_CB = ctypes.CFUNCTYPE(
    None,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_void_p,
)

_JOINERS = frozenset(("'", "\u2019", "-"))
_COMBINING_CATS = frozenset(("Mn", "Mc"))


class SpellBackend:
    """Abstract interface for a spell-checking engine."""

    @property
    def available(self) -> bool:
        return False

    def list_languages(self) -> list[str]:
        return []

    def dict_exists(self, lang: str) -> bool:
        return False

    def select_language(self, lang: str) -> bool:
        return False

    def check(self, word: str) -> bool:
        return True

    def suggest(self, word: str, limit: int = 5) -> list[str]:
        return []

    def close(self) -> None:
        pass


class NullBackend(SpellBackend):
    """Graceful no-op backend used when no spell-check library is installed."""


def _load_enchant_library() -> Optional[ctypes.CDLL]:
    """Load ``libenchant-2`` directly, avoiding reliance on ``find_library`` alone."""
    candidates: list[str] = ["libenchant-2.so.2", "libenchant-2.so"]
    found = ctypes.util.find_library("enchant-2")
    if found and found not in candidates:
        candidates.append(found)
    for name in candidates:
        try:
            lib = ctypes.CDLL(name)
        except OSError:
            continue
        try:
            lib.enchant_broker_init.argtypes = []
            lib.enchant_broker_init.restype = ctypes.c_void_p
            lib.enchant_broker_free.argtypes = [ctypes.c_void_p]
            lib.enchant_broker_free.restype = None
            lib.enchant_broker_list_dicts.argtypes = [
                ctypes.c_void_p,
                _ENCHANT_LIST_CB,
                ctypes.c_void_p,
            ]
            lib.enchant_broker_list_dicts.restype = None
            lib.enchant_broker_dict_exists.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
            lib.enchant_broker_dict_exists.restype = ctypes.c_int
            lib.enchant_broker_request_dict.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
            lib.enchant_broker_request_dict.restype = ctypes.c_void_p
            lib.enchant_broker_free_dict.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            lib.enchant_broker_free_dict.restype = None
            lib.enchant_dict_check.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_ssize_t,
            ]
            lib.enchant_dict_check.restype = ctypes.c_int
            lib.enchant_dict_suggest.argtypes = [
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_ssize_t,
                ctypes.POINTER(ctypes.c_size_t),
            ]
            lib.enchant_dict_suggest.restype = ctypes.POINTER(ctypes.c_char_p)
            lib.enchant_dict_free_string_list.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_char_p),
            ]
            lib.enchant_dict_free_string_list.restype = None
        except AttributeError:
            continue
        return lib
    return None


class EnchantBackend(SpellBackend):
    """Direct ``ctypes`` wrapper around ``libenchant-2``."""

    def __init__(self, lib: Optional[ctypes.CDLL] = None):
        self._lib = lib if lib is not None else _load_enchant_library()
        self._broker: Optional[int] = None
        self._dict: Optional[int] = None
        self._lang: Optional[str] = None
        if self._lib is not None:
            broker = self._lib.enchant_broker_init()
            self._broker = broker if broker else None

    @property
    def available(self) -> bool:
        return self._lib is not None and self._broker is not None

    def list_languages(self) -> list[str]:
        if not self.available:
            return []
        found: set[str] = set()

        def _collect(lang_tag, _prov_name, _prov_desc, _prov_file, _user_data):
            if lang_tag:
                found.add(lang_tag.decode("utf-8", errors="replace"))

        cb = _ENCHANT_LIST_CB(_collect)
        self._lib.enchant_broker_list_dicts(self._broker, cb, None)
        return sorted(found)

    def dict_exists(self, lang: str) -> bool:
        if not self.available or not lang:
            return False
        raw = lang.encode("utf-8")
        if not raw:
            return False
        return bool(self._lib.enchant_broker_dict_exists(self._broker, raw))

    def _free_current_dict(self) -> None:
        if self._lib is not None and self._broker and self._dict:
            d = self._dict
            self._dict = None
            self._lang = None
            self._lib.enchant_broker_free_dict(self._broker, d)

    def select_language(self, lang: str) -> bool:
        if not self.available or not lang:
            self._free_current_dict()
            return False
        if self._dict and self._lang == lang:
            return True
        self._free_current_dict()
        raw = lang.encode("utf-8")
        if not raw:
            return False
        handle = self._lib.enchant_broker_request_dict(self._broker, raw)
        if not handle:
            return False
        self._dict = handle
        self._lang = lang
        return True

    def check(self, word: str) -> bool:
        if not self.available or not self._dict or not word:
            return True
        raw = word.encode("utf-8")
        if not raw:
            return True
        rc = int(self._lib.enchant_dict_check(self._dict, raw, len(raw)))
        # Enchant returns 0 if valid, >0 if misspelled, <0 on error (treat error as no-op).
        return rc <= 0

    def suggest(self, word: str, limit: int = 5) -> list[str]:
        if not self.available or not self._dict or not word or limit <= 0:
            return []
        raw = word.encode("utf-8")
        if not raw:
            return []
        count = ctypes.c_size_t(0)
        arr = self._lib.enchant_dict_suggest(
            self._dict, raw, len(raw), ctypes.byref(count)
        )
        if not arr:
            return []
        suggestions: list[str] = []
        seen: set[str] = set()
        try:
            for i in range(int(count.value)):
                item = arr[i]
                if item:
                    decoded = item.decode("utf-8", errors="replace")
                    if decoded and decoded not in seen:
                        seen.add(decoded)
                        suggestions.append(decoded)
                        if len(suggestions) >= limit:
                            break
        finally:
            self._lib.enchant_dict_free_string_list(self._dict, arr)
        return suggestions

    def close(self) -> None:
        lib = self._lib
        broker = self._broker
        d = self._dict
        self._dict = None
        self._lang = None
        self._broker = None
        if lib is None or not broker:
            return
        try:
            if d:
                lib.enchant_broker_free_dict(broker, d)
        finally:
            lib.enchant_broker_free(broker)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def available_languages(backend: Optional[SpellBackend] = None) -> list[str]:
    """Return sorted language codes available from Enchant (or ``backend``)."""
    if backend is not None:
        return backend.list_languages()
    probe = EnchantBackend()
    try:
        return probe.list_languages()
    finally:
        probe.close()


def _system_locale_candidates() -> list[str]:
    """Collect normalized locale tags from environment / Python locale."""
    candidates: list[str] = []
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        val = os.environ.get(var, "").strip()
        if val and val.upper() not in ("C", "POSIX"):
            candidates.append(val)
    try:
        loc = locale.getlocale()[0]
        if loc and loc.upper() not in ("C", "POSIX"):
            candidates.append(loc)
    except Exception:
        pass
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        tag = raw.split(".", 1)[0].split("@", 1)[0].replace("-", "_").strip()
        if tag and tag not in seen:
            seen.add(tag)
            cleaned.append(tag)
    return cleaned


def _match_language_tag(requested: str, available: list[str]) -> Optional[str]:
    """Match ``requested`` against ``available`` (exact, case/sep-insensitive, prefix)."""
    if not requested or not available:
        return None
    norm = requested.split(".", 1)[0].split("@", 1)[0].replace("-", "_").strip()
    if not norm:
        return None
    if norm in available:
        return norm
    lower_map = {tag.replace("-", "_").lower(): tag for tag in available}
    if norm.lower() in lower_map:
        return lower_map[norm.lower()]
    prefix = norm.split("_", 1)[0].lower()
    if not prefix:
        return None
    matches = [
        tag for tag in available
        if tag.replace("-", "_").lower() == prefix
        or tag.replace("-", "_").lower().startswith(prefix + "_")
    ]
    if not matches:
        return None
    if prefix == "en":
        for pref in ("en_US", "en_GB"):
            if pref in matches:
                return pref
    return matches[0]


def _masked_spans(text: str, fmt: SubtitleFormat) -> list[tuple[int, int]]:
    """Return merged, sorted spans in ``text`` that must be skipped as boundaries."""
    is_ass = fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA)
    patterns: list[re.Pattern[str]] = [_URL_RE, _EMAIL_RE, _BIDI_OR_ANCHOR_RE]
    if is_ass:
        patterns.extend((BLOCK_PATTERN, _ASS_ESCAPE_RE))
    else:
        patterns.extend((_HTML_TAG_RE, _HTML_ENTITY_RE, _ASS_BRACE_TAG_RE))

    raw_spans: list[tuple[int, int]] = []
    for pat in patterns:
        for m in pat.finditer(text):
            raw_spans.append((m.start(), m.end()))
    if not raw_spans:
        return []
    raw_spans.sort()
    merged: list[tuple[int, int]] = [raw_spans[0]]
    for s, e in raw_spans[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            if e > pe:
                merged[-1] = (ps, e)
        else:
            merged.append((s, e))
    return merged


def _is_word_core_char(ch: str) -> bool:
    return (
        ch.isalpha()
        or ch.isdigit()
        or ch == "_"
        or unicodedata.category(ch) in _COMBINING_CATS
    )


def _is_letter_or_mark(ch: str) -> bool:
    return ch.isalpha() or unicodedata.category(ch) in _COMBINING_CATS


def _scan_slice_words(
    text: str, seg_start: int, seg_end: int
) -> Iterator[tuple[int, int, str]]:
    """Yield ``(start, end, word)`` tokens from ``text[seg_start:seg_end]``."""
    i = seg_start
    while i < seg_end:
        ch = text[i]
        if not _is_word_core_char(ch):
            i += 1
            continue
        start = i
        has_digit_or_underscore = ch.isdigit() or ch == "_"
        i += 1
        while i < seg_end:
            c = text[i]
            if _is_word_core_char(c):
                if c.isdigit() or c == "_":
                    has_digit_or_underscore = True
                i += 1
            elif (
                c in _JOINERS
                and i + 1 < seg_end
                and _is_letter_or_mark(text[i - 1])
                and _is_letter_or_mark(text[i + 1])
            ):
                i += 1
            else:
                break
        end = i
        if has_digit_or_underscore:
            continue
        token = text[start:end]
        base_len = sum(1 for c in token if unicodedata.category(c) not in _COMBINING_CATS)
        if base_len < 2 or not any(c.isalpha() for c in token):
            continue
        yield (start, end, token)


def iter_checkable_words(
    text: str, fmt: SubtitleFormat = SubtitleFormat.SRT
) -> Iterator[tuple[int, int, str]]:
    """Yield ``(start, end, word)`` buffer offsets for spell-checkable words.

    Skips ASS ``{...}`` blocks and ``\\N``/``\\n``/``\\h`` escapes (treating them
    as word boundaries), SRT/VTT HTML tags and entities, URLs, emails,
    ``\\ufffc`` anchors, BiDi control characters, tokens containing digits or
    underscores, and words shorter than 2 base characters.
    """
    if not text:
        return
    masked = _masked_spans(text, fmt)
    cursor = 0
    for ms, me in masked:
        if ms > cursor:
            yield from _scan_slice_words(text, cursor, ms)
        cursor = max(cursor, me)
    if cursor < len(text):
        yield from _scan_slice_words(text, cursor, len(text))


class SpellChecker:
    """High-level spell checker with auto language resolution, caching, and user dict."""

    def __init__(
        self,
        language: str = "auto",
        config_dir: Optional[str] = None,
        backend: Optional[SpellBackend] = None,
    ):
        self._owns_backend = backend is None
        self._backend: SpellBackend = backend if backend is not None else EnchantBackend()
        self._config_dir = config_dir
        self._requested_language = (language or "auto").strip() or "auto"
        self._active_language: Optional[str] = None
        self._cache: dict[str, bool] = {}
        self._user_words: set[str] = set()
        self._user_words_cf: set[str] = set()
        self._ignored_words: set[str] = set()
        self._ignored_words_cf: set[str] = set()

        self._load_user_dictionary()
        self.set_language(self._requested_language)

    def _existing_user_dict_path(self) -> str:
        if self._config_dir is not None:
            return os.path.join(self._config_dir, _USER_DICT_FILENAME)
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        return os.path.join(base, "gsub", _USER_DICT_FILENAME)

    def _load_user_dictionary(self) -> None:
        path = self._existing_user_dict_path()
        if not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    word = line.strip()
                    if word:
                        self._user_words.add(word)
                        self._user_words_cf.add(word.casefold())
        except OSError:
            pass

    def _save_user_dictionary(self) -> None:
        target = os.path.join(get_config_dir(self._config_dir), _USER_DICT_FILENAME)
        content = "".join(f"{w}\n" for w in sorted(self._user_words, key=str.casefold))
        _atomic_write_text(target, content)

    def available_languages(self) -> list[str]:
        if not self._backend.available:
            return []
        return self._backend.list_languages()

    @property
    def active_language(self) -> Optional[str]:
        return self._active_language

    @property
    def is_available(self) -> bool:
        return bool(self._backend.available and self._active_language is not None)

    def _resolve_language(self, requested: str, available: list[str]) -> Optional[str]:
        if not available:
            return None
        req = (requested or "auto").strip()
        if req.lower() != "auto":
            return _match_language_tag(req, available)
        for cand in _system_locale_candidates():
            matched = _match_language_tag(cand, available)
            if matched:
                return matched
        for fallback in ("en_US", "en_GB"):
            matched = _match_language_tag(fallback, available)
            if matched:
                return matched
        return available[0]

    def set_language(self, lang: str) -> None:
        self._requested_language = (lang or "auto").strip() or "auto"
        self._cache.clear()
        if not self._backend.available:
            self._active_language = None
            return
        resolved = self._resolve_language(self._requested_language, self.available_languages())
        if resolved and self._backend.select_language(resolved):
            self._active_language = resolved
        else:
            self._active_language = None

    def ignore_word(self, word: str) -> None:
        cleaned = (word or "").strip()
        if not cleaned:
            return
        self._ignored_words.add(cleaned)
        self._ignored_words_cf.add(cleaned.casefold())
        self._cache.clear()

    def add_to_dictionary(self, word: str) -> None:
        cleaned = (word or "").strip()
        if not cleaned:
            return
        self._user_words.add(cleaned)
        self._user_words_cf.add(cleaned.casefold())
        self._cache.clear()
        self._save_user_dictionary()

    def check_word(self, word: str) -> bool:
        if not word or not self.is_available:
            return True
        cf = word.casefold()
        if word in self._ignored_words or cf in self._ignored_words_cf:
            return True
        if word in self._user_words or cf in self._user_words_cf:
            return True
        cached = self._cache.get(word)
        if cached is not None:
            return cached
        result = bool(self._backend.check(word))
        if len(self._cache) >= 8192:
            self._cache.clear()
        self._cache[word] = result
        return result

    def suggest(self, word: str, limit: int = 5) -> list[str]:
        if not word or not self.is_available or limit <= 0:
            return []
        raw = self._backend.suggest(word, limit=max(limit * 2, limit + 5))
        seen: set[str] = set()
        deduped: list[str] = []
        for item in raw:
            if item and item not in seen:
                seen.add(item)
                deduped.append(item)
                if len(deduped) >= limit:
                    break
        return deduped

    def find_misspelled(
        self, text: str, fmt: SubtitleFormat = SubtitleFormat.SRT
    ) -> list[tuple[int, int, str]]:
        if not text or not self.is_available:
            return []
        return [
            (start, end, word)
            for start, end, word in iter_checkable_words(text, fmt)
            if not self.check_word(word)
        ]

    def close(self) -> None:
        if self._owns_backend:
            self._owns_backend = False
            self._backend.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
