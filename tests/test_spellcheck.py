"""GTK-free unit tests for gsub.spellcheck (tokenizer, SpellChecker, EnchantBackend)."""

from __future__ import annotations

import os
import pytest

from gsub.models import SubtitleFormat
from gsub.spellcheck import (
    EnchantBackend,
    NullBackend,
    SpellBackend,
    SpellChecker,
    available_languages,
    iter_checkable_words,
)


class _FakeBackend(SpellBackend):
    """Deterministic in-memory spell backend for unit tests."""

    def __init__(self, dicts: dict[str, set[str]], suggestions: dict[str, list[str]] | None = None):
        self._dicts = dicts
        self._suggestions = suggestions or {}
        self._active: str | None = None
        self.check_calls = 0
        self.closed = False

    @property
    def available(self) -> bool:
        return not self.closed

    def list_languages(self) -> list[str]:
        return sorted(self._dicts.keys())

    def dict_exists(self, lang: str) -> bool:
        return lang in self._dicts

    def select_language(self, lang: str) -> bool:
        if lang in self._dicts:
            self._active = lang
            return True
        self._active = None
        return False

    def check(self, word: str) -> bool:
        self.check_calls += 1
        if self._active is None:
            return True
        words = self._dicts[self._active]
        return word in words or word.lower() in words

    def suggest(self, word: str, limit: int = 5) -> list[str]:
        return list(self._suggestions.get(word, []))[:limit]

    def close(self) -> None:
        self.closed = True
        self._active = None


@pytest.mark.unit
class TestTokenizer:
    def test_ass_skips_override_blocks_and_splits_on_escapes(self):
        text = r"{\i1\b1}Hello\Nwrld\hagain\nhelo{\i0}"
        tokens = list(iter_checkable_words(text, SubtitleFormat.ASS))
        words = [w for _s, _e, w in tokens]
        assert words == ["Hello", "wrld", "again", "helo"]
        for s, e, w in tokens:
            assert text[s:e] == w

    def test_ass_skips_comment_blocks(self):
        text = "{comment helo}valid wrld"
        tokens = list(iter_checkable_words(text, SubtitleFormat.ASS))
        assert [w for _s, _e, w in tokens] == ["valid", "wrld"]

    def test_srt_skips_html_tags_and_entities(self):
        text = '<i>helo</i> <font color="#FF0000">Tom &amp; Jery</font><br/>ok'
        tokens = list(iter_checkable_words(text, SubtitleFormat.SRT))
        assert [w for _s, _e, w in tokens] == ["helo", "Tom", "Jery", "ok"]
        for s, e, w in tokens:
            assert text[s:e] == w

    def test_skips_urls_emails_digits_underscores_short_words_and_controls(self):
        text = (
            "Visit https://example.com/helo or www.badword.org or bob@wrld.net "
            "at 1080p MP4 foo_bar a I \ufffc\u202bhelo\u202c \u200fwrld\u200f"
        )
        tokens = list(iter_checkable_words(text, SubtitleFormat.SRT))
        assert [w for _s, _e, w in tokens] == ["Visit", "or", "or", "at", "helo", "wrld"]
        for s, e, w in tokens:
            assert text[s:e] == w

    def test_preserves_internal_apostrophes_hyphens_and_combining_marks(self):
        text = "don't it\u2019s co-op Wait--what 'quoted' -dash- cafe\u0301 مَرْحَبًا"
        tokens = list(iter_checkable_words(text, SubtitleFormat.SRT))
        assert [w for _s, _e, w in tokens] == [
            "don't",
            "it\u2019s",
            "co-op",
            "Wait",
            "what",
            "quoted",
            "dash",
            "cafe\u0301",
            "مَرْحَبًا",
        ]
        for s, e, w in tokens:
            assert text[s:e] == w


@pytest.mark.unit
class TestSpellChecker:
    def test_auto_language_resolution_and_explicit_language(self, tmp_path, monkeypatch):
        monkeypatch.setenv("LC_ALL", "en_GB.UTF-8")
        backend = _FakeBackend({"en_GB": {"colour", "hello"}, "en_US": {"color", "hello"}})
        checker = SpellChecker(language="auto", config_dir=str(tmp_path), backend=backend)
        assert checker.is_available is True
        assert checker.active_language == "en_GB"
        assert checker.check_word("colour") is True
        assert checker.check_word("color") is False

        checker.set_language("en_US")
        assert checker.active_language == "en_US"
        assert checker.check_word("color") is True
        assert checker.check_word("colour") is False

        # Missing explicitly requested language disables checking cleanly (no false flags).
        checker.set_language("fr_FR")
        assert checker.active_language is None
        assert checker.is_available is False
        assert checker.check_word("bonjour") is True
        assert checker.find_misspelled("bonjour helo") == []

    def test_cache_invalidation_ignore_and_persistent_user_dict(self, tmp_path):
        backend = _FakeBackend(
            {"en_US": {"hello", "world"}},
            suggestions={"helo": ["hello", "hello", "halo", "help"]},
        )
        cfg = str(tmp_path / "cfg")
        checker = SpellChecker(language="en_US", config_dir=cfg, backend=backend)

        assert checker.check_word("helo") is False
        first_calls = backend.check_calls
        # Cached second lookup does not hit backend again.
        assert checker.check_word("helo") is False
        assert backend.check_calls == first_calls

        # Deduplicated suggestions.
        assert checker.suggest("helo", limit=2) == ["hello", "halo"]

        # Session ignore accepts exact and casefolded variants without touching disk.
        checker.ignore_word("wrld")
        assert checker.check_word("wrld") is True
        assert checker.check_word("WRLD") is True
        assert not os.path.exists(os.path.join(cfg, "user_dictionary.txt"))

        # Add to dictionary persists atomically and reloads in a fresh instance.
        checker.add_to_dictionary("GsubName")
        assert checker.check_word("GsubName") is True
        assert checker.check_word("gsubname") is True
        dict_file = os.path.join(cfg, "user_dictionary.txt")
        assert os.path.isfile(dict_file)
        assert "GsubName" in open(dict_file, encoding="utf-8").read()

        reloaded = SpellChecker(language="en_US", config_dir=cfg, backend=backend)
        assert reloaded.check_word("GsubName") is True
        # Session-only ignored word is NOT persisted across instances.
        assert reloaded.check_word("wrld") is False

    def test_null_backend_graceful_noop(self, tmp_path):
        checker = SpellChecker(language="auto", config_dir=str(tmp_path), backend=NullBackend())
        assert checker.is_available is False
        assert checker.active_language is None
        assert checker.available_languages() == []
        assert checker.check_word("helo") is True
        assert checker.suggest("helo") == []
        assert checker.find_misspelled("helo wrld") == []
        assert available_languages(NullBackend()) == []

    def test_find_misspelled_returns_exact_buffer_offsets(self, tmp_path):
        backend = _FakeBackend({"en_US": {"hello", "world"}})
        checker = SpellChecker(language="en_US", config_dir=str(tmp_path), backend=backend)
        src = "<i>hello</i> wrld &amp; helo"
        spans = checker.find_misspelled(src, SubtitleFormat.SRT)
        assert [(src[s:e], w) for s, e, w in spans] == [("wrld", "wrld"), ("helo", "helo")]


@pytest.mark.unit
def test_real_enchant_backend_smoke(tmp_path):
    """Smoke test against the real libenchant-2 library when en_US is installed."""
    backend = EnchantBackend()
    try:
        if not backend.available or "en_US" not in backend.list_languages():
            pytest.skip("libenchant-2 with en_US dictionary not available")
        checker = SpellChecker(language="en_US", config_dir=str(tmp_path), backend=backend)
        assert checker.is_available is True
        assert checker.active_language == "en_US"
        assert checker.check_word("hello") is True
        assert checker.check_word("don't") is True
        assert checker.check_word("helo") is False
        assert checker.check_word("wrld") is False
        sugg = checker.suggest("wrld", limit=5)
        assert "world" in sugg
        assert checker.check_word("") is True
    finally:
        backend.close()
        # Double close is safe.
        backend.close()
