"""GTK-free unit tests for Gsub's pure-Python translation engine, commands, and preferences."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, fields
import gc
import io
import json
import os
import pickle
import stat
import threading
import urllib.error
import urllib.parse

import pytest

from gsub.commands import (
    AddEntryCommand,
    BatchTranslateCommand,
    CommandManager,
    DuplicateEntryCommand,
    MoveEntriesCommand,
    MoveEntryCommand,
    TranslateEntriesCommand,
)
from gsub.commands.batch_commands import prune_batch_history
from gsub.commands.text_commands import MergeEntriesCommand, SplitEntryCommand
from gsub.models import ASSStyle, SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
from gsub.recovery import document_from_dict, document_to_dict
from gsub.preferences import AppPreferences, load_preferences, save_preferences
from gsub.translation import (
    AuthError,
    CueInput,
    CueStatus,
    DeepLProvider,
    GeminiProvider,
    GoogleFreeProvider,
    LANGUAGES,
    LibreTranslateProvider,
    NetworkError,
    OPENAI_COMPAT_PRESETS,
    OpenAICompatProvider,
    PROVIDER_ORDER,
    PROVIDERS,
    ProviderResponseError,
    RTL_LANGUAGE_CODES,
    RateLimitError,
    SOURCE_LANGUAGES,
    SecretStore,
    TranslationCancelledError,
    TranslationRunResult,
    TranslationService,
    TranslationSession,
    TranslationSettings,
    get_provider,
    is_rtl_language,
    is_translatable_cue,
    post_process_rtl,
    protect_markup,
    restore_markup,
    suggest_translated_filename,
)
import gsub.translation.providers as providers_mod
import gsub.translation.secrets as secrets_mod


class _FakeHTTPResponse:
    def __init__(self, payload, status: int = 200):
        if isinstance(payload, (dict, list)):
            self._data = json.dumps(payload).encode("utf-8")
        elif isinstance(payload, str):
            self._data = payload.encode("utf-8")
        else:
            self._data = bytes(payload)
        self.status = status

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _make_http_error(
    code: int,
    body: str | dict = "",
    *,
    url: str = "https://example.test",
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body.encode("utf-8")
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs=headers or {},
        fp=io.BytesIO(raw),
    )


@dataclass
class _DummyBatchItem:
    document: SubtitleDocument
    modified: bool = False
    file_path: str | None = None


def _make_entry(
    idx: int,
    start_ms: int,
    end_ms: int,
    text: str,
    *,
    style: str | None = None,
    actor: str = "",
    is_comment: bool = False,
) -> SubtitleEntry:
    return SubtitleEntry(
        index=idx,
        start_time=TimeCode.from_milliseconds(start_ms),
        end_time=TimeCode.from_milliseconds(end_ms),
        text=text,
        style=style,
        actor=actor,
        is_comment=is_comment,
    )


# ---------------------------------------------------------------------------
# Models & Settings
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_models_constants_and_rtl_detection():
    assert PROVIDER_ORDER == (
        "google_free",
        "openai_compat",
        "gemini",
        "deepl",
        "libretranslate",
    )
    assert set(PROVIDERS.keys()) == set(PROVIDER_ORDER)
    assert len(LANGUAGES) >= 40
    assert SOURCE_LANGUAGES[0] == ("auto", "Auto-detect")
    assert SOURCE_LANGUAGES[1:] == LANGUAGES

    assert set(OPENAI_COMPAT_PRESETS.keys()) == {
        "openai",
        "ollama",
        "lmstudio",
        "openrouter",
        "deepseek",
        "custom",
    }
    assert OPENAI_COMPAT_PRESETS["openai"].requires_key is True
    assert OPENAI_COMPAT_PRESETS["ollama"].requires_key is False
    assert OPENAI_COMPAT_PRESETS["lmstudio"].requires_key is False
    assert OPENAI_COMPAT_PRESETS["openrouter"].requires_key is True
    assert OPENAI_COMPAT_PRESETS["deepseek"].requires_key is True
    assert OPENAI_COMPAT_PRESETS["custom"].requires_key is False

    for code in ("ar", "ar-EG", "he", "he_IL", "iw", "fa", "ur", "ckb", "ug", "AR"):
        assert is_rtl_language(code) is True
    for code in ("en", "en-US", "fr", "zh-Hans", "", "   ", None):
        assert is_rtl_language(code) is False  # type: ignore[arg-type]
    assert {"ar", "he", "iw", "fa", "ur", "ps", "sd", "yi", "ku", "ckb", "dv", "ug"} <= RTL_LANGUAGE_CODES


@pytest.mark.unit
def test_translation_settings_coercion_and_roundtrip():
    defaults = TranslationSettings()
    assert defaults.provider == "google_free"
    assert defaults.source_language == "auto"
    assert defaults.target_language == "en"
    assert defaults.batch_size == 20
    assert defaults.timeout_seconds == 60
    assert defaults.skip_comments is True
    assert defaults.apply_rtl_polish is True

    coerced = TranslationSettings.from_dict(
        {
            "provider": "unknown_provider",
            "source_language": " AUTO ",
            "target_language": "auto",
            "openai_preset": "bogus",
            "openai_base_url": "https://api.example.com/v1/",
            "deepl_use_free_api": "false",
            "deepl_formality": "invalid_formality",
            "libretranslate_url": "  ",
            "batch_size": 999,
            "timeout_seconds": 1,
            "skip_comments": "no",
            "apply_rtl_polish": "0",
            "api_key": "must-be-ignored",
        }
    )
    assert coerced.provider == "google_free"
    assert coerced.source_language == "auto"
    assert coerced.target_language == "en"
    assert coerced.openai_preset == "openai"
    assert coerced.openai_base_url == "https://api.example.com/v1"
    assert coerced.deepl_use_free_api is False
    assert coerced.deepl_formality == "default"
    assert coerced.libretranslate_url == "http://localhost:5000"
    assert coerced.batch_size == 100
    assert coerced.timeout_seconds == 5
    assert coerced.skip_comments is False
    assert coerced.apply_rtl_polish is False
    assert "api_key" not in coerced.to_dict()

    roundtrip = TranslationSettings.from_dict(coerced.to_dict())
    assert roundtrip == coerced
    assert TranslationSettings.from_dict(None) == TranslationSettings()
    assert TranslationSettings(batch_size=0).batch_size == 1
    assert TranslationSettings(timeout_seconds=999).timeout_seconds == 300


@pytest.mark.unit
def test_translation_settings_preset_defaults_when_url_or_model_omitted():
    for preset_id, preset in OPENAI_COMPAT_PRESETS.items():
        direct = TranslationSettings(openai_preset=preset_id)
        assert direct.openai_preset == preset_id
        assert direct.openai_base_url == preset.base_url
        assert direct.openai_model == preset.default_model

        loaded = TranslationSettings.from_dict({"openai_preset": preset_id})
        assert loaded.openai_preset == preset_id
        assert loaded.openai_base_url == preset.base_url
        assert loaded.openai_model == preset.default_model

    # Explicit None values in from_dict also resolve to preset defaults
    from_none = TranslationSettings.from_dict(
        {
            "openai_preset": "ollama",
            "openai_base_url": None,
            "openai_model": None,
        }
    )
    assert from_none.openai_base_url == "http://localhost:11434/v1"
    assert from_none.openai_model == "llama3.2"

    # Explicit overrides (including empty strings) are preserved verbatim
    custom_ollama = TranslationSettings(
        openai_preset="ollama",
        openai_base_url="http://192.168.1.10:11434/v1/",
        openai_model="qwen2.5",
    )
    assert custom_ollama.openai_base_url == "http://192.168.1.10:11434/v1"
    assert custom_ollama.openai_model == "qwen2.5"
    assert TranslationSettings.from_dict(custom_ollama.to_dict()) == custom_ollama

    explicit_blank = TranslationSettings(
        openai_preset="openai",
        openai_base_url="",
        openai_model="",
    )
    assert explicit_blank.openai_base_url == ""
    assert explicit_blank.openai_model == ""
    assert TranslationSettings.from_dict(explicit_blank.to_dict()) == explicit_blank


# ---------------------------------------------------------------------------
# Markup protection, cue filtering, and RTL polish
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_is_translatable_cue_filters_non_translatable():
    comment = _make_entry(1, 0, 1000, "Translator note", is_comment=True)
    assert is_translatable_cue(comment, SubtitleFormat.ASS, skip_comments=True)[0] is False
    assert is_translatable_cue(comment, SubtitleFormat.ASS, skip_comments=False) == (True, "")

    empty = _make_entry(2, 0, 1000, "   ")
    assert is_translatable_cue(empty, SubtitleFormat.SRT)[0] is False

    drawing = _make_entry(3, 0, 1000, r"{\an7\p1}m 0 0 l 100 0 100 100 0 100{\p0}")
    ok, reason = is_translatable_cue(drawing, SubtitleFormat.ASS)
    assert ok is False
    assert "drawing" in reason.lower()

    ass_tag_only = _make_entry(4, 0, 1000, r"{\pos(320,240)\fad(100,100)}")
    assert is_translatable_cue(ass_tag_only, SubtitleFormat.ASS)[0] is False

    srt_tag_only = _make_entry(5, 0, 1000, '<i><font color="#fff">   </font></i>')
    assert is_translatable_cue(srt_tag_only, SubtitleFormat.SRT)[0] is False

    normal_ass = _make_entry(6, 0, 1000, r"{\an8}Hello {\i1}world{\i0}")
    assert is_translatable_cue(normal_ass, SubtitleFormat.ASS) == (True, "")


@pytest.mark.unit
def test_markup_protect_and_restore_plain_ass_srt_vtt():
    # Plain text fast path
    plain = protect_markup("Hello world!", SubtitleFormat.SRT)
    assert plain.had_markup is False
    assert plain.text == "Hello world!"
    assert restore_markup("Bonjour le monde!", plain) == "Bonjour le monde!"

    # ASS leading & trailing override blocks stripped verbatim + inline tokens
    ass_src = r"{\an8\pos(320,50)}Hello {\i1}brave{\i0}\Nnew\hworld{\r}"
    prot_ass = protect_markup(ass_src, SubtitleFormat.ASS)
    assert prot_ass.had_markup is True
    assert prot_ass.leading_blocks == r"{\an8\pos(320,50)}"
    assert prot_ass.trailing_blocks == r"{\r}"
    assert prot_ass.text == "Hello <t0/>brave<t1/><t2/>new<t3/>world"
    assert prot_ass.tokens == (r"{\i1}", r"{\i0}", r"\N", r"\h")

    # Tolerant restoration with spacing/case/closing variants
    llm_output = "مرحبا <t0 />شجاع<T1><t2></t2>جديد<t3 />عالم"
    restored = restore_markup(llm_output, prot_ass)
    assert restored == r"{\an8\pos(320,50)}مرحبا {\i1}شجاع{\i0}\Nجديد\hعالم{\r}"

    # Mixed ASS vector drawing + visible text protects entire drawing run
    mixed_ass = r"{\p1}m 0 0 l 10 10{\p0}Label"
    prot_mixed = protect_markup(mixed_ass, SubtitleFormat.ASS)
    assert prot_mixed.text == "<t0/>Label"
    assert restore_markup("<t0/>تسمية", prot_mixed) == r"{\p1}m 0 0 l 10 10{\p0}تسمية"

    # SRT & WebVTT HTML/voice/timestamp tags
    srt_src = '<i>Hello</i> <font color="#ff0000">world</font><br/>Next'
    prot_srt = protect_markup(srt_src, SubtitleFormat.SRT)
    assert prot_srt.text == "<t0/>Hello<t1/> <t2/>world<t3/><t4/>Next"
    assert restore_markup("<t0/>Hola<t1/> <t2/>mundo<t3/><t4/>Siguiente", prot_srt) == (
        '<i>Hola</i> <font color="#ff0000">mundo</font><br/>Siguiente'
    )

    vtt_src = "<v Mary><c.yellow>Hi</c><00:01:02.345> there</v>"
    prot_vtt = protect_markup(vtt_src, SubtitleFormat.VTT)
    assert prot_vtt.text == "<t0/><t1/>Hi<t2/><t3/> there<t4/>"
    assert restore_markup("<t0/><t1/>Salut<t2/><t3/> là<t4/>", prot_vtt) == (
        "<v Mary><c.yellow>Salut</c><00:01:02.345> là</v>"
    )

    # Out-of-range placeholder index does not crash
    assert restore_markup("<t0/>ok<t99/>", prot_srt).endswith("<t99/>")


@pytest.mark.unit
def test_post_process_rtl_applies_only_to_rtl_languages():
    arabic_misplaced = r"{\an8}!مرحبا بالعالم"
    polished = post_process_rtl(arabic_misplaced, SubtitleFormat.ASS, "ar")
    assert polished.startswith(r"{\an8}")
    assert "!" in polished
    assert not polished[len(r"{\an8}") :].startswith("!")

    # Non-RTL target language is returned unchanged
    assert post_process_rtl("!Hello world", SubtitleFormat.SRT, "fr") == "!Hello world"


# ---------------------------------------------------------------------------
# SecretStore
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_secret_store_env_and_file_fallback_0600(tmp_path, monkeypatch):
    cfg_dir = str(tmp_path / "gsub")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    store = SecretStore(config_dir=cfg_dir, enable_keyring=False)
    assert store.has_keyring() is False
    assert store.env_var_name("openai_compat") == "OPENAI_API_KEY"
    assert store.env_var_name("gemini") == "GEMINI_API_KEY"
    assert store.env_var_name("deepl") == "DEEPL_API_KEY"
    assert store.env_var_name("libretranslate") == "LIBRETRANSLATE_API_KEY"
    assert store.env_var_name("google_free") is None

    assert store.get_api_key("openai_compat") == ("", "none")

    assert store.set_api_key("openai_compat", "sk-test-secret-123") == "file"
    secrets_path = os.path.join(cfg_dir, "secrets.json")
    assert os.path.isfile(secrets_path)
    mode = stat.S_IMODE(os.stat(secrets_path).st_mode)
    assert mode == 0o600

    assert store.get_api_key("openai_compat") == ("sk-test-secret-123", "file")
    assert store.get_stored_key("openai_compat") == ("sk-test-secret-123", "file")

    # Env var overrides get_api_key but NOT get_stored_key
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-override")
    assert store.get_api_key("openai_compat") == ("sk-env-override", "env")
    assert store.get_stored_key("openai_compat") == ("sk-test-secret-123", "file")

    # Clearing with blank string deletes the stored key
    assert store.set_api_key("openai_compat", "   ") == "cleared"
    assert store.get_stored_key("openai_compat") == ("", "none")
    assert not os.path.exists(secrets_path)


@pytest.mark.unit
def test_secret_store_mocked_keyring_and_runtime_fallback(tmp_path, monkeypatch):
    cfg_dir = str(tmp_path / "gsub")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    keyring_db: dict[str, str] = {}
    should_fail = {"store": False, "lookup": False}

    class _FakeSchemaFlags:
        NONE = 0

    class _FakeAttrType:
        STRING = 0

    class _FakeSchema:
        @staticmethod
        def new(name, flags, attrs):
            assert name == "io.github.obaidaalbitar.gsub.TranslationApiKey"
            assert "provider" in attrs
            return ("schema", name)

    class _FakeSecretMod:
        COLLECTION_DEFAULT = "default"
        Schema = _FakeSchema
        SchemaFlags = _FakeSchemaFlags
        SchemaAttributeType = _FakeAttrType

        @staticmethod
        def password_store_sync(schema, attrs, collection, label, password, cancellable):
            if should_fail["store"]:
                raise RuntimeError("keyring locked")
            keyring_db[attrs["provider"]] = password
            return True

        @staticmethod
        def password_lookup_sync(schema, attrs, cancellable):
            if should_fail["lookup"]:
                raise RuntimeError("dbus unavailable")
            return keyring_db.get(attrs["provider"])

        @staticmethod
        def password_clear_sync(schema, attrs, cancellable):
            keyring_db.pop(attrs["provider"], None)
            return True

    monkeypatch.setattr(secrets_mod, "_import_secret_module", lambda: _FakeSecretMod)

    store = SecretStore(config_dir=cfg_dir, enable_keyring=True)
    assert store.has_keyring() is True

    # Seed fallback file first; storing to keyring should clean up stale file copy
    file_store = SecretStore(config_dir=cfg_dir, enable_keyring=False)
    file_store.set_api_key("gemini", "old-file-key")
    assert os.path.exists(os.path.join(cfg_dir, "secrets.json"))

    assert store.set_api_key("gemini", "gem-keyring-key") == "keyring"
    assert store.get_api_key("gemini") == ("gem-keyring-key", "keyring")
    assert not os.path.exists(os.path.join(cfg_dir, "secrets.json"))

    # Runtime keyring failure falls back cleanly to 0600 file
    should_fail["store"] = True
    assert store.set_api_key("deepl", "deepl-fallback-key") == "file"
    should_fail["lookup"] = True
    assert store.get_api_key("deepl") == ("deepl-fallback-key", "file")

    # Delete removes from both keyring and file
    should_fail["lookup"] = False
    store.delete_api_key("gemini")
    store.delete_api_key("deepl")
    assert store.get_api_key("gemini") == ("", "none")
    assert store.get_api_key("deepl") == ("", "none")


@pytest.mark.unit
def test_secret_store_never_logs_api_key(tmp_path, monkeypatch, caplog):
    cfg_dir = str(tmp_path / "gsub")
    secret_val = "sk-super-sensitive-token-98765"

    class _FailingSecret:
        COLLECTION_DEFAULT = "default"

        class SchemaFlags:
            NONE = 0

        class SchemaAttributeType:
            STRING = 0

        class Schema:
            @staticmethod
            def new(name, flags, attrs):
                return ("schema", name)

        @staticmethod
        def password_store_sync(*args):
            raise RuntimeError("keyring boom")

        @staticmethod
        def password_lookup_sync(*args):
            raise RuntimeError("keyring boom")

        @staticmethod
        def password_clear_sync(*args):
            raise RuntimeError("keyring boom")

    monkeypatch.setattr(secrets_mod, "_import_secret_module", lambda: _FailingSecret)
    with caplog.at_level("DEBUG", logger="gsub.translation.secrets"):
        store = SecretStore(config_dir=cfg_dir, enable_keyring=True)
        store.set_api_key("openai_compat", secret_val)
        assert store.get_stored_key("openai_compat") == (secret_val, "file")
        store.delete_api_key("openai_compat")

    assert secret_val not in caplog.text


# ---------------------------------------------------------------------------
# HTTP Helper & Providers
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_http_errors_retries_and_cancellation(monkeypatch):
    monkeypatch.setattr(providers_mod, "_RETRY_BASE_DELAY", 0.0)
    provider = OpenAICompatProvider()
    settings = TranslationSettings(provider="openai_compat", openai_preset="openai")
    cues = [CueInput(index=0, text="Hello")]

    # 401 -> AuthError immediately
    monkeypatch.setattr(
        providers_mod.urllib.request,
        "urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(
            _make_http_error(401, {"error": {"message": "Invalid key"}})
        ),
    )
    with pytest.raises(AuthError, match="Invalid key"):
        provider.translate_batch(cues, settings, "bad-key")

    # 429 -> retries then RateLimitError
    attempts = {"n": 0}

    def _always_429(req, timeout=None):
        attempts["n"] += 1
        raise _make_http_error(429, "Too many requests", headers={"Retry-After": "0"})

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _always_429)
    with pytest.raises(RateLimitError) as exc_info:
        provider.translate_batch(cues, settings, "sk-key")
    assert attempts["n"] == 3
    assert exc_info.value.retry_after == 0.0

    # 503 transient -> succeeds on second attempt
    calls = {"n": 0}

    def _flaky_503(req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _make_http_error(503, "Service unavailable")
        return _FakeHTTPResponse(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"translations": [{"id": 0, "text": "Hola"}]}
                            )
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _flaky_503)
    assert provider.translate_batch(cues, settings, "sk-key") == {0: "Hola"}
    assert calls["n"] == 2

    # URLError and TimeoutError -> NetworkError
    monkeypatch.setattr(
        providers_mod.urllib.request,
        "urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(urllib.error.URLError("DNS fail")),
    )
    with pytest.raises(NetworkError, match="DNS fail"):
        provider.translate_batch(cues, settings, "sk-key")

    monkeypatch.setattr(
        providers_mod.urllib.request,
        "urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(TimeoutError("timed out")),
    )
    with pytest.raises(NetworkError, match="timed out"):
        provider.translate_batch(cues, settings, "sk-key")

    # Malformed non-JSON content -> ProviderResponseError
    monkeypatch.setattr(
        providers_mod.urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeHTTPResponse(
            {"choices": [{"message": {"content": "Sorry, cannot comply."}}]}
        ),
    )
    with pytest.raises(ProviderResponseError):
        provider.translate_batch(cues, settings, "sk-key")

    # Pre-set cancel_event raises TranslationCancelledError before hitting network
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(TranslationCancelledError):
        provider.translate_batch(cues, settings, "sk-key", cancel_event=cancel)


@pytest.mark.unit
def test_openai_compat_provider_fences_missing_retry_and_presets(monkeypatch):
    monkeypatch.setattr(providers_mod, "_RETRY_BASE_DELAY", 0.0)
    provider = OpenAICompatProvider()

    # Preset & localhost key requirements
    assert provider.requires_api_key(TranslationSettings(openai_preset="openai")) is True
    assert provider.requires_api_key(TranslationSettings(openai_preset="ollama")) is False
    assert provider.requires_api_key(TranslationSettings(openai_preset="lmstudio")) is False
    assert (
        provider.requires_api_key(
            TranslationSettings(
                openai_preset="openai",
                openai_base_url="http://127.0.0.1:8080/v1",
            )
        )
        is False
    )

    captured_requests: list[tuple[str, dict[str, str], dict]] = []

    def _fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        captured_requests.append((req.full_url, dict(req.header_items()), body))
        if len(captured_requests) == 1:
            # Return markdown-fenced JSON missing cue id 1 to trigger retry!
            content = 'Here you go:\n```json\n{"translations": [{"id": 0, "text": "Bonjour"}]}\n```'
        else:
            content = '{"translations": [{"id": 1, "text": "Monde"}]}'
        return _FakeHTTPResponse({"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _fake_urlopen)

    settings = TranslationSettings(
        provider="openai_compat",
        openai_preset="openai",
        target_language="fr",
        glossary="Hero = Héros",
        custom_instructions="Keep informal tone.",
    )
    cues = [
        CueInput(index=0, text="Hello", actor="Alice", context_before=("Earlier line",)),
        CueInput(index=1, text="World", actor="Bob", context_after=("Next line",)),
    ]
    out = provider.translate_batch(cues, settings, "sk-secret")
    assert out == {0: "Bonjour", 1: "Monde"}
    assert len(captured_requests) == 2

    url, headers, payload = captured_requests[0]
    assert url == "https://api.openai.com/v1/chat/completions"
    assert headers.get("Authorization") == "Bearer sk-secret"
    sys_msg = payload["messages"][0]["content"]
    usr_msg = json.loads(payload["messages"][1]["content"])
    assert "Hero = Héros" in sys_msg
    assert "Keep informal tone." in sys_msg
    assert usr_msg["context_before"] == ["Earlier line"]
    assert usr_msg["context_after"] == ["Next line"]
    assert usr_msg["cues"][0]["actor"] == "Alice"

    # test_connection falls back from /models 404 to /chat/completions
    test_urls: list[str] = []

    def _test_conn_urlopen(req, timeout=None):
        test_urls.append(req.full_url)
        if req.full_url.endswith("/models"):
            raise _make_http_error(404, "Not found")
        return _FakeHTTPResponse({"choices": [{"message": {"content": "OK"}}]})

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _test_conn_urlopen)
    ok, msg = provider.test_connection(settings, "sk-secret")
    assert ok is True
    assert len(test_urls) == 2
    assert test_urls[0].endswith("/models")
    assert test_urls[1].endswith("/chat/completions")

    # Fallback when server rejects response_format with HTTP 400
    seen_rf: list[bool] = []

    def _reject_response_format(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        has_rf = "response_format" in body
        seen_rf.append(has_rf)
        if has_rf:
            raise _make_http_error(400, "response_format not supported")
        return _FakeHTTPResponse(
            {"choices": [{"message": {"content": '[{"id": 0, "text": "Salut"}]'}}]}
        )

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _reject_response_format)
    assert provider.translate_batch([CueInput(index=0, text="Hi")], settings, "sk-secret") == {
        0: "Salut"
    }
    assert seen_rf == [True, False]


@pytest.mark.unit
def test_gemini_provider_header_auth_and_json_output(monkeypatch):
    monkeypatch.setattr(providers_mod, "_RETRY_BASE_DELAY", 0.0)
    provider = GeminiProvider()
    assert provider.requires_api_key(TranslationSettings(provider="gemini")) is True

    seen: list[tuple[str, dict[str, str], dict | None]] = []

    def _fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        seen.append((req.full_url, dict(req.header_items()), body))
        if req.get_method() == "GET":
            return _FakeHTTPResponse({"displayName": "Gemini 2.5 Flash"})
        return _FakeHTTPResponse(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {"translations": [{"id": 0, "text": "مرحبا <t0/>عالم"}]}
                                    )
                                }
                            ]
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _fake_urlopen)
    settings = TranslationSettings(
        provider="gemini",
        gemini_model="gemini-2.5-flash",
        target_language="ar",
    )
    out = provider.translate_batch(
        [CueInput(index=0, text="Hello <t0/>world")],
        settings,
        "gem-secret-key",
    )
    assert out == {0: "مرحبا <t0/>عالم"}
    url, headers, payload = seen[0]
    # Security invariant: API key MUST be in header and NEVER in query string!
    assert "gem-secret-key" not in url
    assert "?" not in url
    header_map = {k.lower(): v for k, v in headers.items()}
    assert header_map["x-goog-api-key"] == "gem-secret-key"
    assert payload is not None
    assert payload["generationConfig"]["responseMimeType"] == "application/json"

    ok, msg = provider.test_connection(settings, "gem-secret-key")
    assert ok is True
    assert "Gemini 2.5 Flash" in msg
    assert "gem-secret-key" not in seen[1][0]

    # Blocked prompt raises ProviderResponseError
    monkeypatch.setattr(
        providers_mod.urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeHTTPResponse(
            {"promptFeedback": {"blockReason": "SAFETY"}}
        ),
    )
    with pytest.raises(ProviderResponseError, match="SAFETY"):
        provider.translate_batch([CueInput(index=0, text="Hello")], settings, "gem-secret-key")


@pytest.mark.unit
def test_deepl_provider_xml_tags_mapping_context_and_usage(monkeypatch):
    monkeypatch.setattr(providers_mod, "_RETRY_BASE_DELAY", 0.0)
    provider = DeepLProvider()
    captured: list[tuple[str, dict[str, str], dict | None]] = []

    def _fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        captured.append((req.full_url, dict(req.header_items()), body))
        if req.full_url.endswith("/v2/usage"):
            return _FakeHTTPResponse({"character_count": 1200, "character_limit": 500000})
        return _FakeHTTPResponse(
            {
                "translations": [
                    {"text": "<t0/>Tom &amp; Jerry<t1/>"},
                    {"text": "Hallo Welt"},
                ]
            }
        )

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _fake_urlopen)

    settings = TranslationSettings(
        provider="deepl",
        source_language="zh-Hans",
        target_language="en",
        deepl_use_free_api=True,
        deepl_formality="prefer_less",
        custom_instructions="Keep names untouched.",
    )
    cues = [
        CueInput(index=0, text="<t0/>Tom & Jerry<t1/>", context_before=("Previously...",)),
        CueInput(index=1, text="Hello world", context_after=("Later...",)),
    ]
    out = provider.translate_batch(cues, settings, "deepl-key:fx")
    assert out == {0: "<t0/>Tom & Jerry<t1/>", 1: "Hallo Welt"}

    url, headers, payload = captured[0]
    assert url == "https://api-free.deepl.com/v2/translate"
    assert headers.get("Authorization") == "DeepL-Auth-Key deepl-key:fx"
    assert payload is not None
    assert payload["source_lang"] == "ZH"
    assert payload["target_lang"] == "EN-US"
    assert payload["tag_handling"] == "xml"
    assert payload["formality"] == "prefer_less"
    assert payload["text"][0] == "<t0/>Tom &amp; Jerry<t1/>"
    assert "Previously..." in payload["context"]
    assert "Keep names untouched." in payload["context"]

    # Pro API URL + zh-Hant mapping + test_connection /v2/usage
    pro_settings = TranslationSettings(
        provider="deepl",
        deepl_use_free_api=False,
        target_language="zh-Hant",
    )
    assert provider._map_target_lang("zh-Hant") == "ZH-HANT"
    assert provider._map_target_lang("pt") == "PT-BR"
    ok, msg = provider.test_connection(pro_settings, "pro-key")
    assert ok is True
    assert captured[1][0] == "https://api.deepl.com/v2/usage"
    assert "1,200" in msg


@pytest.mark.unit
def test_libretranslate_batch_and_per_cue_fallback(monkeypatch):
    monkeypatch.setattr(providers_mod, "_RETRY_BASE_DELAY", 0.0)
    provider = LibreTranslateProvider()
    settings = TranslationSettings(
        provider="libretranslate",
        libretranslate_url="http://localhost:5000",
        source_language="en",
        target_language="es",
    )
    cues = [CueInput(index=0, text="One"), CueInput(index=1, text="Two")]

    # Batch array success
    def _batch_ok(req, timeout=None):
        if req.full_url.endswith("/languages"):
            return _FakeHTTPResponse([{"code": "en"}, {"code": "es"}])
        body = json.loads(req.data.decode("utf-8"))
        assert body["q"] == ["One", "Two"]
        assert body["api_key"] == "lt-key"
        return _FakeHTTPResponse({"translatedText": ["Uno", "Dos"]})

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _batch_ok)
    assert provider.translate_batch(cues, settings, "lt-key") == {0: "Uno", 1: "Dos"}
    ok, msg = provider.test_connection(settings, "")
    assert ok is True
    assert "2 languages" in msg

    # Array rejected (HTTP 400) -> automatic per-cue fallback
    seen_q: list = []

    def _reject_array(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        seen_q.append(body["q"])
        if isinstance(body["q"], list):
            raise _make_http_error(400, "Array q not supported")
        return _FakeHTTPResponse({"translatedText": f"es:{body['q']}"})

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _reject_array)
    assert provider.translate_batch(cues, settings, "") == {0: "es:One", 1: "es:Two"}
    assert seen_q == [["One", "Two"], "One", "Two"]


@pytest.mark.unit
def test_google_free_batching_budget_and_marker_mismatch_fallback(monkeypatch):
    monkeypatch.setattr(providers_mod, "_RETRY_BASE_DELAY", 0.0)
    provider = GoogleFreeProvider()
    settings = TranslationSettings(
        provider="google_free",
        source_language="en",
        target_language="de",
    )
    cues = [
        CueInput(index=0, text="Hello"),
        CueInput(index=1, text="Good morning"),
        CueInput(index=2, text="Goodbye"),
    ]

    # Happy path: batched into 1 HTTP GET with numeric markers & multi-line cue preserved
    cues_multiline = [
        CueInput(index=0, text="Hello\nFriend"),
        CueInput(index=1, text="Good morning"),
        CueInput(index=2, text="Goodbye"),
    ]
    calls = {"n": 0}

    def _batch_markers_ok(req, timeout=None):
        calls["n"] += 1
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query)
        q_text = qs["q"][0]
        translated = (
            q_text.replace("Hello", "Hallo")
            .replace("Friend", "Freund")
            .replace("Good morning", "Guten Morgen")
            .replace("Goodbye", "Auf Wiedersehen")
        )
        return _FakeHTTPResponse([[[translated, q_text]]])

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _batch_markers_ok)
    assert provider.translate_batch(cues_multiline, settings) == {
        0: "Hallo\nFreund",
        1: "Guten Morgen",
        2: "Auf Wiedersehen",
    }
    assert calls["n"] == 1

    # Marker mismatch triggers clean per-cue fallback
    fallback_queries: list[str] = []

    def _mangled_marker(req, timeout=None):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(req.full_url).query)
        q_text = qs["q"][0]
        fallback_queries.append(q_text)
        if "[7391000]" in q_text:
            return _FakeHTTPResponse([[["broken output without markers", q_text]]])
        return _FakeHTTPResponse([[[f"de:{q_text}", q_text]]])

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _mangled_marker)
    assert provider.translate_batch(cues, settings) == {
        0: "de:Hello",
        1: "de:Good morning",
        2: "de:Goodbye",
    }
    assert len(fallback_queries) == 4  # 1 failed batch + 3 individual fallbacks

    # Large batch splits cleanly under ~1500 char URL budget
    long_cues = [CueInput(index=i, text="A" * 600) for i in range(4)]
    chunks = provider._pack_chunks(long_cues)
    assert len(chunks) >= 2
    assert sum(len(c) for c in chunks) == 4

    # test_connection translates "Hello"
    ok, msg = provider.test_connection(settings)
    assert ok is True
    assert "de:Hello" in msg

    with pytest.raises(ValueError, match="Unknown translation provider"):
        get_provider("does_not_exist")


# ---------------------------------------------------------------------------
# TranslationSession
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_translation_session_snapshot_edits_and_external_alignment():
    doc = SubtitleDocument(format=SubtitleFormat.SRT)
    e0 = _make_entry(1, 0, 2000, "First")
    e1 = _make_entry(2, 3000, 5000, "Second")
    doc.entries = [e0, e1]

    session = TranslationSession()
    assert session.is_active is False

    session.snapshot_document(doc)
    assert session.is_active is True
    assert session.reference_path is None
    assert session.get_original_text(e0) == "First"
    assert session.get_status(e0) is CueStatus.UNTRANSLATED

    # Mutate e0, mark translated, insert a new entry before e0
    e0.text = "الأول"
    session.mark_translated(e0)
    inserted = _make_entry(1, 0, 500, "Inserted")
    doc.entries.insert(0, inserted)
    doc.reindex()

    # Refresh snapshot preserves e0's original text & TRANSLATED status
    session.snapshot_document(doc)
    assert session.get_original_text(e0) == "First"
    assert session.get_status(e0) is CueStatus.TRANSLATED
    assert session.get_original_text(inserted) == "Inserted"
    assert session.get_status(inserted) is CueStatus.UNTRANSLATED

    session.mark_edited(e0)
    assert session.get_status(e0) is CueStatus.EDITED
    session.mark_failed(e1, "Timeout")
    assert session.get_status(e1) is CueStatus.FAILED
    assert session.get_error(e1) == "Timeout"
    session.mark_skipped(inserted, "Empty")
    assert session.get_status(inserted) is CueStatus.SKIPPED
    assert session.get_error(inserted) == "Empty"

    counts = session.counts(doc)
    assert counts[CueStatus.EDITED] == 1
    assert counts[CueStatus.FAILED] == 1
    assert counts[CueStatus.SKIPPED] == 1

    session.mark_reverted(e0)
    assert session.get_status(e0) is CueStatus.UNTRANSLATED
    assert session.get_error(e0) == ""

    # External reference: exact index alignment when same length
    ref_same = SubtitleDocument(format=SubtitleFormat.SRT)
    ref_same.entries = [
        _make_entry(1, 0, 1000, "Ref A"),
        _make_entry(2, 1000, 2000, "Ref B"),
        _make_entry(3, 2000, 3000, "Ref C"),
    ]
    session.load_external_reference(doc, ref_same, ref_path="/tmp/ref.srt")
    assert session.reference_path == "/tmp/ref.srt"
    assert session.get_original_text(inserted) == "Ref A"
    assert session.get_original_text(e0) == "Ref B"
    assert session.get_original_text(e1) == "Ref C"

    # External reference: timestamp overlap + nearest fallback when lengths differ
    ref_diff = SubtitleDocument(format=SubtitleFormat.SRT)
    ref_diff.entries = [
        _make_entry(1, 0, 1500, "Early Ref"),
        _make_entry(2, 3200, 4800, "Mid Ref"),
    ]
    doc_target = SubtitleDocument(format=SubtitleFormat.SRT)
    t0 = _make_entry(1, 200, 1400, "Cue 0")
    t1 = _make_entry(2, 3000, 5000, "Cue 1")
    t2 = _make_entry(3, 9000, 10000, "Cue 2 (no overlap)")
    doc_target.entries = [t0, t1, t2]

    session.load_external_reference(doc_target, ref_diff, ref_path="/tmp/diff.srt")
    assert session.get_original_text(t0) == "Early Ref"
    assert session.get_original_text(t1) == "Mid Ref"
    assert session.get_original_text(t2) == "Mid Ref"  # nearest by time distance
    # Index fallback works when entry is None
    assert session.get_original_text(None, index=0) == "Early Ref"


@pytest.mark.unit
def test_translation_session_no_index_fallback_for_live_untracked_entry():
    doc = SubtitleDocument(format=SubtitleFormat.SRT)
    e0 = _make_entry(1, 0, 2000, "Original line 0")
    e1 = _make_entry(2, 2500, 4500, "Original line 1")
    doc.entries = [e0, e1]

    session = TranslationSession()
    session.snapshot_document(doc)
    e0.text = "[ES] Original line 0"
    session.mark_translated(e0)

    cm = CommandManager()
    # Insert a new cue at index 0 (shifts e0 to index 1)
    inserted = _make_entry(1, 0, 500, "Brand new cue")
    cm.execute(AddEntryCommand(doc, inserted, position=0))
    assert doc.entries[0] is inserted
    assert doc.entries[1] is e0

    # Untracked live entry MUST NOT inherit shifted index 0's original text
    assert session.get_original_text(inserted, 0) is None
    assert session.get_status(inserted) is CueStatus.UNTRANSLATED
    # Read-only lookup must not register a finalizer for untracked entries
    assert session.entry_key(inserted) not in session._finalizers

    # Explicit index-only lookup (entry=None) still resolves _originals_by_index
    assert session.get_original_text(None, 0) == "Original line 0"
    # Shifted original entry still resolves by identity at its new index
    assert session.get_original_text(e0, 1) == "Original line 0"
    assert session.get_status(e0) is CueStatus.TRANSLATED

    # Duplicate cue at index 1 (e0) -> duplicated cue at index 2 is untracked
    cm.execute(DuplicateEntryCommand(doc, 1))
    duplicated = doc.entries[2]
    assert duplicated is not e0
    assert session.entry_key(duplicated) != session.entry_key(e0)
    assert session.get_original_text(duplicated, 2) is None
    assert session.get_original_text(duplicated, 0) is None
    assert session.get_status(duplicated) is CueStatus.UNTRANSLATED


@pytest.mark.unit
def test_translation_session_entry_key_prevents_gc_aba_collision_and_evicts():
    doc = SubtitleDocument(format=SubtitleFormat.SRT)
    deleted_count = 60
    doc.entries = [
        _make_entry(i + 1, i * 1000, (i + 1) * 1000, f"Old cue {i}")
        for i in range(deleted_count)
    ]

    session = TranslationSession()
    session.snapshot_document(doc)
    old_keys = set()
    for i, entry in enumerate(doc.entries):
        key = session.entry_key(entry)
        assert key == TranslationSession.entry_key(entry)
        assert isinstance(key, int)
        old_keys.add(key)
        if i % 3 == 0:
            session.mark_translated(entry)
        elif i % 3 == 1:
            session.mark_failed(entry, f"Err {i}")
        else:
            session.mark_edited(entry)

    assert len(old_keys) == deleted_count
    assert len(session._originals_by_id) == deleted_count
    assert len(session._finalizers) == deleted_count

    # Drop all strong references to the deleted entries and force GC
    doc.entries.clear()
    del entry
    gc.collect()

    # Finalizers evicted deleted entry state (no unbounded memory growth)
    assert len(session._originals_by_id) == 0
    assert len(session._status_by_id) == 0
    assert len(session._errors_by_id) == 0
    assert len(session._finalizers) == 0

    # Allocate 250 fresh SubtitleEntry objects (likely reusing freed addresses)
    fresh_entries = [
        _make_entry(i + 1, i * 500, (i + 1) * 500, f"New cue {i}")
        for i in range(250)
    ]
    fresh_keys = {session.entry_key(e) for e in fresh_entries}
    assert len(fresh_keys) == 250
    assert fresh_keys.isdisjoint(old_keys)

    for idx, fresh in enumerate(fresh_entries):
        assert session.get_original_text(fresh, idx) is None
        assert session.get_status(fresh) is CueStatus.UNTRANSLATED
        assert session.get_error(fresh) == ""

    # Fallback key handling for slotted weakrefable objects and primitives
    class _SlottedEntry:
        __slots__ = ("text", "__weakref__")

        def __init__(self, text: str) -> None:
            self.text = text

    slotted = _SlottedEntry("Custom")
    slotted_key = session.entry_key(slotted)
    assert isinstance(slotted_key, int)
    assert slotted_key not in fresh_keys
    session.mark_translated(slotted)
    assert session.get_status(slotted) is CueStatus.TRANSLATED
    del slotted
    gc.collect()
    assert slotted_key not in session._status_by_id

    # Non-weakrefable primitive fallback stays disjoint from monotonic ints
    none_key = TranslationSession.entry_key(None)
    assert isinstance(none_key, str)
    assert none_key not in fresh_keys

    # Clearing a session detaches remaining finalizers cleanly
    keep = _make_entry(1, 0, 1000, "Keep")
    session.mark_translated(keep)
    assert len(session._finalizers) == 1
    session.clear()
    assert len(session._finalizers) == 0
    assert session.is_active is False


@pytest.mark.unit
@pytest.mark.command
def test_move_split_merge_undo_preserves_session_identity_and_model_invariants():
    doc = SubtitleDocument(format=SubtitleFormat.SRT, modified=True)
    e0 = _make_entry(1, 0, 4000, "Hello world")
    e1 = _make_entry(2, 5000, 9000, "How are you?")
    e2 = _make_entry(3, 10000, 14000, "Good night")
    doc.entries = [e0, e1, e2]

    # Model invariants: _tracking_token never leaks into equality, repr, fields,
    # asdict, pickle, or crash-recovery serialization
    clone_same_data = _make_entry(1, 0, 4000, "Hello world")
    assert e0 == clone_same_data
    assert TranslationSession.entry_key(e0) != TranslationSession.entry_key(clone_same_data)
    assert "_tracking_token" not in repr(e0)
    assert "_tracking_token" not in {f.name for f in fields(SubtitleEntry)}
    assert "_tracking_token" not in asdict(e0)
    assert asdict(e0) == asdict(clone_same_data)
    recovered = document_from_dict(document_to_dict(doc))
    assert asdict(recovered) == asdict(doc)
    unpickled = pickle.loads(pickle.dumps(e0))
    assert unpickled == e0
    assert TranslationSession.entry_key(unpickled) == TranslationSession.entry_key(e0)
    deep_copy = deepcopy(e0)
    assert TranslationSession.entry_key(deep_copy) == TranslationSession.entry_key(e0)
    del clone_same_data, recovered, unpickled, deep_copy

    session = TranslationSession()
    session.snapshot_document(doc)
    k0 = session.entry_key(e0)
    k1 = session.entry_key(e1)
    k2 = session.entry_key(e2)

    e0.text = "[ES] Hello world"
    e1.text = "[ES] How are you?"
    e2.text = "[ES] Good night"
    session.mark_translated(e0)
    session.mark_edited(e1)
    session.mark_failed(e2, "HTTP 429")

    cm = CommandManager()

    # 1. Move cue 0 -> index 1, then Split at index 1, force GC, then Undo Split
    cm.execute(MoveEntryCommand(doc, 0, 1))
    assert [e.text for e in doc.entries] == [
        "[ES] How are you?",
        "[ES] Hello world",
        "[ES] Good night",
    ]
    assert session.entry_key(doc.entries[1]) == k0

    cm.execute(SplitEntryCommand(doc, 1, 10, split_ms=2000))
    assert len(doc.entries) == 4
    left_half, right_half = doc.entries[1], doc.entries[2]
    assert session.entry_key(left_half) not in {k0, k1, k2}
    assert session.entry_key(right_half) not in {k0, k1, k2}
    assert session.entry_key(left_half) != session.entry_key(right_half)
    # Neither split half falsely inherits cue #0's or cue #1's original/status
    assert session.get_original_text(left_half, 1) is None
    assert session.get_original_text(right_half, 2) is None
    assert session.get_status(left_half) is CueStatus.UNTRANSLATED
    assert session.get_status(right_half) is CueStatus.UNTRANSLATED

    # Drop local ref to original e0 and force GC while split snapshot sits on undo stack
    del e0
    gc.collect()

    # Undo Split must restore exact original key, reference text, and status!
    assert cm.undo() is True
    assert len(doc.entries) == 3
    restored_0 = doc.entries[1]
    assert restored_0.text == "[ES] Hello world"
    assert session.entry_key(restored_0) == k0
    assert session.get_original_text(restored_0, 1) == "Hello world"
    assert session.get_status(restored_0) is CueStatus.TRANSLATED

    # Redo + Undo again keeps stable identity across repeated history transitions
    assert cm.redo() is True
    assert session.entry_key(doc.entries[1]) == session.entry_key(left_half)
    assert session.entry_key(doc.entries[2]) == session.entry_key(right_half)
    assert cm.undo() is True
    assert session.entry_key(doc.entries[1]) == k0
    assert session.get_original_text(doc.entries[1], 1) == "Hello world"
    assert session.get_status(doc.entries[1]) is CueStatus.TRANSLATED

    # 2. MoveEntriesCommand + MergeEntriesCommand + GC + Undo Merge
    cm.execute(MoveEntriesCommand(doc, [1], -1))
    assert session.entry_key(doc.entries[0]) == k0
    assert session.entry_key(doc.entries[1]) == k1

    cm.execute(MergeEntriesCommand(doc, [1, 2]))
    assert len(doc.entries) == 2
    merged_entry = doc.entries[1]
    assert session.entry_key(merged_entry) not in {k0, k1, k2}
    assert session.get_original_text(merged_entry, 1) is None
    assert session.get_status(merged_entry) is CueStatus.UNTRANSLATED

    # Drop local refs to e1, e2 and force GC while merged snapshot sits on undo stack
    del e1, e2
    gc.collect()

    assert cm.undo() is True
    assert len(doc.entries) == 3
    restored_1, restored_2 = doc.entries[1], doc.entries[2]
    assert session.entry_key(restored_1) == k1
    assert session.get_original_text(restored_1, 1) == "How are you?"
    assert session.get_status(restored_1) is CueStatus.EDITED

    assert session.entry_key(restored_2) == k2
    assert session.get_original_text(restored_2, 2) == "Good night"
    assert session.get_status(restored_2) is CueStatus.FAILED
    assert session.get_error(restored_2) == "HTTP 429"


@pytest.mark.unit
def test_load_external_reference_empty_file_does_not_activate_or_clobber():
    doc = SubtitleDocument(format=SubtitleFormat.SRT)
    e0 = _make_entry(1, 0, 1500, "Hello")
    e1 = _make_entry(2, 2000, 3500, "World")
    doc.entries = [e0, e1]

    empty_ref = SubtitleDocument(format=SubtitleFormat.SRT)
    assert empty_ref.entries == []

    # 1. Inactive session stays inactive when given an empty external reference
    session = TranslationSession()
    matched = session.load_external_reference(doc, empty_ref, ref_path="/tmp/empty.srt")
    assert matched == 0
    assert session.is_active is False
    assert session.reference_path is None
    assert session.get_original_text(e0, 0) is None
    assert session.get_original_text(None, 0) is None

    # 2. Active in-place session is preserved untouched on empty external reference
    session.snapshot_document(doc)
    e0.text = "مرحبا"
    session.mark_translated(e0)
    matched = session.load_external_reference(doc, empty_ref, ref_path="/tmp/empty.srt")
    assert matched == 0
    assert session.is_active is True
    assert session.reference_path is None
    assert session.get_original_text(e0, 0) == "Hello"
    assert session.get_status(e0) is CueStatus.TRANSLATED
    assert session.get_original_text(e1, 1) == "World"

    # 3. Valid external reference returns matched cue count and activates reference_path
    valid_ref = SubtitleDocument(format=SubtitleFormat.SRT)
    valid_ref.entries = [
        _make_entry(1, 0, 1500, "Ext One"),
        _make_entry(2, 2000, 3500, "Ext Two"),
    ]
    matched = session.load_external_reference(doc, valid_ref, ref_path="/tmp/good.srt")
    assert matched == 2
    assert session.is_active is True
    assert session.reference_path == "/tmp/good.srt"
    assert session.get_original_text(e0, 0) == "Ext One"

    # 4. Loading an empty reference after a valid external reference preserves the valid one
    matched = session.load_external_reference(doc, empty_ref, ref_path="/tmp/empty2.srt")
    assert matched == 0
    assert session.is_active is True
    assert session.reference_path == "/tmp/good.srt"
    assert session.get_original_text(e0, 0) == "Ext One"
    assert session.get_original_text(e1, 1) == "Ext Two"

    # 5. Empty target document also matches 0 cues and leaves an inactive session inactive
    empty_doc = SubtitleDocument(format=SubtitleFormat.SRT)
    fresh_session = TranslationSession()
    assert fresh_session.load_external_reference(empty_doc, valid_ref, ref_path="/tmp/good.srt") == 0
    assert fresh_session.is_active is False
    assert fresh_session.reference_path is None


# ---------------------------------------------------------------------------
# TranslationService
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_translation_service_chunking_context_rtl_and_cancellation(monkeypatch):
    doc = SubtitleDocument(format=SubtitleFormat.ASS)
    doc.styles = [ASSStyle(name="Default", encoding=1)]
    doc.entries = [
        _make_entry(1, 0, 1000, "Comment note", style="Default", is_comment=True),
        _make_entry(2, 1000, 2000, r"{\p1}m 0 0 l 10 10{\p0}", style="Default"),
        _make_entry(3, 2000, 3000, r"Hello {\i1}world{\i0}!", style="Default", actor="Hero"),
        _make_entry(4, 3000, 4000, "How are you?", style="Default"),
        _make_entry(5, 4000, 5000, "See you soon.", style="Default"),
    ]

    recorded_batches: list[list[CueInput]] = []

    class _FakeProvider:
        id = "fake"
        display_name = "Fake"

        def requires_api_key(self, settings):
            return False

        def translate_batch(self, cues, settings, api_key="", *, cancel_event=None):
            recorded_batches.append(list(cues))
            out = {}
            for c in cues:
                if c.index == 2:
                    # Inline tag splitting Arabic words + leading misplaced '!'
                    out[c.index] = "!مرحبا <t0/>بالعالم<t1/>"
                else:
                    out[c.index] = f"ar:{c.text}"
            return out

    monkeypatch.setattr(
        "gsub.translation.service.get_provider",
        lambda pid: _FakeProvider(),
    )

    settings = TranslationSettings(
        provider="google_free",
        target_language="ar",
        batch_size=2,
        skip_comments=True,
        apply_rtl_polish=True,
    )
    batch_callbacks: list[tuple[dict[int, str], dict[int, str]]] = []
    progress_events = []

    service = TranslationService()
    result = service.translate_document(
        doc,
        settings,
        on_batch_done=lambda tr, err: batch_callbacks.append((dict(tr), dict(err))),
        on_progress=progress_events.append,
    )

    assert result.cancelled is False
    assert set(result.skipped.keys()) == {0, 1}
    assert set(result.translations.keys()) == {2, 3, 4}
    assert len(recorded_batches) == 2
    assert len(batch_callbacks) == 2
    assert len(progress_events) >= 2

    # Check sliding context skipped comment (0) and drawing (1)!
    first_cue = recorded_batches[0][0]
    assert first_cue.index == 2
    assert first_cue.actor == "Hero"
    assert first_cue.context_before == ()
    assert first_cue.context_after == ("How are you?", "See you soon.")

    last_cue = recorded_batches[1][0]
    assert last_cue.index == 4
    assert last_cue.context_before == ("Hello world!", "How are you?")
    assert last_cue.context_after == ()

    # Markup restored + RTL punctuation polished + ASS style encoding=-1 detected!
    assert r"{\i1}" in result.translations[2]
    assert r"{\i0}" in result.translations[2]
    assert not result.translations[2].startswith("!")
    assert result.rtl_style_names == ["Default"]

    # Document itself was NOT mutated by TranslationService
    assert doc.entries[2].text == r"Hello {\i1}world{\i0}!"

    # Cancellation between batches preserves completed first batch!
    cancel = threading.Event()
    partial_chunks: list[dict[int, str]] = []

    def _cancel_after_first(tr, err):
        partial_chunks.append(dict(tr))
        cancel.set()

    cancelled_res = service.translate_document(
        doc,
        settings,
        cancel_event=cancel,
        on_batch_done=_cancel_after_first,
    )
    assert cancelled_res.cancelled is True
    assert set(cancelled_res.translations.keys()) == {2, 3}
    assert 4 not in cancelled_res.translations
    assert len(partial_chunks) == 1


@pytest.mark.unit
def test_translation_service_requires_api_key_when_needed(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    doc = SubtitleDocument(format=SubtitleFormat.SRT)
    doc.entries = [_make_entry(1, 0, 1000, "Hello")]
    store = SecretStore(config_dir=str(tmp_path / "gsub"), enable_keyring=False)
    service = TranslationService(secret_store=store)
    settings = TranslationSettings(provider="openai_compat", openai_preset="openai")
    with pytest.raises(AuthError):
        service.translate_document(doc, settings)


@pytest.mark.unit
def test_translation_service_partial_batch_error_preserves_succeeded(monkeypatch):
    doc = SubtitleDocument(format=SubtitleFormat.SRT)
    doc.entries = [
        _make_entry(1, 0, 1000, "First"),
        _make_entry(2, 1000, 2000, "Second"),
    ]
    call_num = {"n": 0}

    class _PartialFailProvider:
        id = "fake"
        display_name = "Fake"

        def requires_api_key(self, settings):
            return False

        def translate_batch(self, cues, settings, api_key="", *, cancel_event=None):
            call_num["n"] += 1
            if call_num["n"] == 2:
                raise NetworkError("Connection reset")
            return {c.index: f"fr:{c.text}" for c in cues}

    monkeypatch.setattr(
        "gsub.translation.service.get_provider",
        lambda pid: _PartialFailProvider(),
    )
    service = TranslationService()
    callbacks = []
    res = service.translate_document(
        doc,
        TranslationSettings(provider="google_free", target_language="fr", batch_size=1),
        on_batch_done=lambda tr, err: callbacks.append((dict(tr), dict(err))),
    )
    assert res.translations == {0: "fr:First"}
    assert 1 in res.errors
    assert "Connection reset" in res.errors[1]
    assert callbacks[0] == ({0: "fr:First"}, {})
    assert callbacks[1][0] == {} and 1 in callbacks[1][1]


@pytest.mark.unit
def test_translation_service_cancel_during_final_or_only_batch(monkeypatch):
    # 1. Single/only batch cancelled while provider.translate_batch is running
    doc_single = SubtitleDocument(format=SubtitleFormat.SRT)
    doc_single.entries = [_make_entry(1, 0, 1000, "Only line")]

    class _CancelMidCallProvider:
        id = "fake"
        display_name = "Fake"

        def requires_api_key(self, settings):
            return False

        def translate_batch(self, cues, settings, api_key="", *, cancel_event=None):
            assert cancel_event is not None
            cancel_event.set()
            return {c.index: f"es:{c.text}" for c in cues}

    monkeypatch.setattr(
        "gsub.translation.service.get_provider",
        lambda pid: _CancelMidCallProvider(),
    )
    service = TranslationService()
    batch_callbacks: list[tuple[dict[int, str], dict[int, str]]] = []
    res_single = service.translate_document(
        doc_single,
        TranslationSettings(provider="google_free", target_language="es", batch_size=20),
        cancel_event=threading.Event(),
        on_batch_done=lambda tr, err: batch_callbacks.append((dict(tr), dict(err))),
    )
    assert res_single.cancelled is True
    assert res_single.translations == {}
    assert res_single.errors == {}
    assert batch_callbacks == []

    # 2. Multi-batch: batch 1 completes, batch 2 (final) is cancelled during call
    doc_multi = SubtitleDocument(format=SubtitleFormat.SRT)
    doc_multi.entries = [
        _make_entry(1, 0, 1000, "First"),
        _make_entry(2, 1000, 2000, "Second"),
    ]
    call_num = {"n": 0}

    class _CancelOnFinalBatchProvider:
        id = "fake"
        display_name = "Fake"

        def requires_api_key(self, settings):
            return False

        def translate_batch(self, cues, settings, api_key="", *, cancel_event=None):
            call_num["n"] += 1
            if call_num["n"] == 2 and cancel_event is not None:
                cancel_event.set()
            return {c.index: f"es:{c.text}" for c in cues}

    monkeypatch.setattr(
        "gsub.translation.service.get_provider",
        lambda pid: _CancelOnFinalBatchProvider(),
    )
    multi_callbacks: list[tuple[dict[int, str], dict[int, str]]] = []
    res_multi = service.translate_document(
        doc_multi,
        TranslationSettings(provider="google_free", target_language="es", batch_size=1),
        cancel_event=threading.Event(),
        on_batch_done=lambda tr, err: multi_callbacks.append((dict(tr), dict(err))),
    )
    assert res_multi.cancelled is True
    assert res_multi.translations == {0: "es:First"}
    assert 1 not in res_multi.translations
    assert res_multi.errors == {}
    assert multi_callbacks == [({0: "es:First"}, {})]

    # 3. Cancelled while provider raises a non-cancel TranslationError
    class _CancelThenErrorProvider:
        id = "fake"
        display_name = "Fake"

        def requires_api_key(self, settings):
            return False

        def translate_batch(self, cues, settings, api_key="", *, cancel_event=None):
            if cancel_event is not None:
                cancel_event.set()
            raise NetworkError("Interrupted")

    monkeypatch.setattr(
        "gsub.translation.service.get_provider",
        lambda pid: _CancelThenErrorProvider(),
    )
    err_callbacks: list[tuple[dict[int, str], dict[int, str]]] = []
    res_err = service.translate_document(
        doc_single,
        TranslationSettings(provider="google_free", target_language="es"),
        cancel_event=threading.Event(),
        on_batch_done=lambda tr, err: err_callbacks.append((dict(tr), dict(err))),
    )
    assert res_err.cancelled is True
    assert res_err.translations == {}
    assert res_err.errors == {}
    assert err_callbacks == []


@pytest.mark.unit
def test_translation_service_rate_limit_stops_remaining_batches(monkeypatch):
    doc = SubtitleDocument(format=SubtitleFormat.ASS)
    doc.styles = [ASSStyle(name="Default", encoding=1)]
    doc.entries = [
        _make_entry(1, 0, 1000, r"Hello {\i1}world{\i0}", style="Default"),
        _make_entry(2, 1000, 2000, "Line 2", style="Default"),
        _make_entry(3, 2000, 3000, "Line 3", style="Default"),
        _make_entry(4, 3000, 4000, "Line 4", style="Default"),
        _make_entry(5, 4000, 5000, "Line 5", style="Default"),
        _make_entry(6, 5000, 6000, "Line 6", style="Default"),
    ]

    seen_batches: list[list[int]] = []

    class _RateLimitingProvider:
        id = "fake"
        display_name = "Fake"

        def requires_api_key(self, settings):
            return False

        def translate_batch(self, cues, settings, api_key="", *, cancel_event=None):
            seen_batches.append([c.index for c in cues])
            if len(seen_batches) == 1:
                return {
                    0: "مرحبا <t0/>بالعالم<t1/>",
                    1: "سطر 2",
                }
            raise RateLimitError("Rate limit exceeded (HTTP 429)", retry_after=30.0)

    monkeypatch.setattr(
        "gsub.translation.service.get_provider",
        lambda pid: _RateLimitingProvider(),
    )

    service = TranslationService()
    batch_callbacks: list[tuple[dict[int, str], dict[int, str]]] = []
    progress_events = []

    res = service.translate_document(
        doc,
        TranslationSettings(provider="google_free", target_language="ar", batch_size=2),
        on_batch_done=lambda tr, err: batch_callbacks.append((dict(tr), dict(err))),
        on_progress=progress_events.append,
    )

    # Stopped immediately after batch 2; batch 3 ([4, 5]) was NEVER requested!
    assert seen_batches == [[0, 1], [2, 3]]
    assert res.cancelled is False
    assert set(res.translations.keys()) == {0, 1}
    assert set(res.errors.keys()) == {2, 3}
    assert all("Rate limit" in msg for msg in res.errors.values())
    assert 4 not in res.errors and 5 not in res.errors
    assert len(batch_callbacks) == 2
    assert set(batch_callbacks[0][0].keys()) == {0, 1}
    assert batch_callbacks[1][0] == {} and set(batch_callbacks[1][1].keys()) == {2, 3}
    assert any("rate limit" in p.message.lower() for p in progress_events)
    # ASS RTL style detection still ran for the preserved batch 1 translations!
    assert res.rtl_style_names == ["Default"]


@pytest.mark.unit
def test_translation_service_rtl_style_detection_independent_of_apply_rtl_polish(monkeypatch):
    doc = SubtitleDocument(format=SubtitleFormat.ASS)
    doc.styles = [ASSStyle(name="Default", encoding=1)]
    doc.entries = [
        _make_entry(1, 0, 2000, r"Hello {\i1}world{\i0}!", style="Default"),
    ]

    class _InlineTagProvider:
        id = "fake"
        display_name = "Fake"

        def requires_api_key(self, settings):
            return False

        def translate_batch(self, cues, settings, api_key="", *, cancel_event=None):
            if is_rtl_language(settings.target_language):
                return {0: "!مرحبا <t0/>بالعالم<t1/>"}
            return {0: "!Bonjour <t0/>le monde<t1/>"}

    monkeypatch.setattr(
        "gsub.translation.service.get_provider",
        lambda pid: _InlineTagProvider(),
    )

    service = TranslationService()

    # apply_rtl_polish=False skips post_process_rtl but STILL detects ASS Encoding=-1!
    res_no_polish = service.translate_document(
        doc,
        TranslationSettings(
            provider="google_free",
            target_language="ar",
            apply_rtl_polish=False,
        ),
    )
    assert res_no_polish.translations[0] == r"!مرحبا {\i1}بالعالم{\i0}"
    assert res_no_polish.rtl_style_names == ["Default"]

    # Non-RTL target does not flag RTL styles even with inline tags
    res_ltr = service.translate_document(
        doc,
        TranslationSettings(
            provider="google_free",
            target_language="fr",
            apply_rtl_polish=True,
        ),
    )
    assert res_ltr.rtl_style_names == []


# ---------------------------------------------------------------------------
# Commands (Single & Batch)
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.command
def test_translate_entries_command_undo_redo_and_rtl_style():
    doc = SubtitleDocument(format=SubtitleFormat.ASS)
    doc.styles = [
        ASSStyle(name="Default", encoding=1),
        ASSStyle(name="Signs", encoding=1),
    ]
    doc.entries = [
        _make_entry(1, 0, 1000, "Hello", style="Default"),
        _make_entry(2, 1000, 2000, "World", style="Default"),
    ]
    doc.modified = False

    cmd = TranslateEntriesCommand(
        doc,
        {0: "مرحبا", 1: "World"},  # index 1 unchanged
        rtl_style_names=["Default"],
    )
    assert cmd.changed is True
    assert cmd.applied_count == 1
    assert cmd.updated_style_names == ["Default"]

    cm = CommandManager()
    cm.execute(cmd)
    assert doc.entries[0].text == "مرحبا"
    assert doc.entries[1].text == "World"
    assert doc.get_style_by_name("Default").encoding == -1
    assert doc.get_style_by_name("Signs").encoding == 1
    assert doc.modified is True

    assert cm.undo() is True
    assert doc.entries[0].text == "Hello"
    assert doc.get_style_by_name("Default").encoding == 1
    assert doc.modified is True

    assert cm.redo() is True
    assert doc.entries[0].text == "مرحبا"
    assert doc.get_style_by_name("Default").encoding == -1
    assert doc.modified is True

    noop = TranslateEntriesCommand(doc, {0: "مرحبا"})
    assert noop.changed is False
    assert noop.applied_count == 0


@pytest.mark.unit
@pytest.mark.command
def test_translate_entries_command_undo_after_save_keeps_document_modified():
    doc = SubtitleDocument(format=SubtitleFormat.SRT)
    doc.entries = [_make_entry(1, 0, 1000, "Hello")]
    doc.modified = False  # Opened clean

    cm = CommandManager()
    cm.execute(TranslateEntriesCommand(doc, {0: "Bonjour"}))
    assert doc.entries[0].text == "Bonjour"
    assert doc.modified is True

    # Simulate saving translated document to disk
    doc.modified = False

    # Undoing reverts in-memory text away from the saved file -> MUST be modified!
    assert cm.undo() is True
    assert doc.entries[0].text == "Hello"
    assert doc.modified is True


@pytest.mark.unit
@pytest.mark.command
def test_translate_entries_command_duplicate_ass_style_names_undo():
    # First duplicate style has encoding=1, second has encoding=178.
    # get_style_by_name("Default") always operates on styles[0].
    doc = SubtitleDocument(format=SubtitleFormat.ASS)
    doc.styles = [
        ASSStyle(name="Default", encoding=1),
        ASSStyle(name="Default", encoding=178),
    ]
    doc.entries = [_make_entry(1, 0, 1000, r"Hello {\i1}world{\i0}", style="Default")]

    cm = CommandManager()
    cmd = TranslateEntriesCommand(
        doc,
        {0: r"مرحبا {\i1}بالعالم{\i0}"},
        rtl_style_names=["Default", "Default"],
    )
    cm.execute(cmd)
    assert doc.styles[0].encoding == -1
    assert doc.styles[1].encoding == 178

    assert cm.undo() is True
    assert doc.styles[0].encoding == 1
    assert doc.styles[1].encoding == 178

    # When the first duplicate style ALREADY has encoding=-1, do not record the
    # second duplicate's encoding and corrupt styles[0] on undo.
    doc2 = SubtitleDocument(format=SubtitleFormat.ASS)
    doc2.styles = [
        ASSStyle(name="Default", encoding=-1),
        ASSStyle(name="Default", encoding=178),
    ]
    doc2.entries = [_make_entry(1, 0, 1000, "Hello", style="Default")]
    noop_style_cmd = TranslateEntriesCommand(doc2, {}, rtl_style_names=["Default"])
    assert noop_style_cmd.changed is False
    assert doc2.styles[0].encoding == -1
    assert doc2.styles[1].encoding == 178


@pytest.mark.unit
@pytest.mark.command
def test_batch_translate_command_undo_after_save_keeps_modified():
    doc1 = SubtitleDocument(format=SubtitleFormat.SRT)
    doc1.entries = [_make_entry(1, 0, 1000, "One")]
    item1 = _DummyBatchItem(document=doc1, modified=False, file_path="/tmp/ep1.srt")

    doc2 = SubtitleDocument(format=SubtitleFormat.SRT)
    doc2.entries = [_make_entry(1, 0, 1000, "Two")]
    item2 = _DummyBatchItem(document=doc2, modified=False, file_path="/tmp/ep2.srt")

    cm = CommandManager()
    cmd = BatchTranslateCommand([(item1, {0: "Un"}), (item2, {0: "Deux"})])
    cm.execute(cmd)
    assert item1.modified is True and doc1.modified is True
    assert item2.modified is True and doc2.modified is True

    # Simulate saving item1 (both flags cleared), while item2 stays unsaved
    item1.modified = False
    doc1.modified = False

    assert cm.undo() is True
    assert doc1.entries[0].text == "One"
    assert doc2.entries[0].text == "Two"
    # Saved item MUST be marked modified after undo (in-memory differs from disk!)
    assert item1.modified is True
    assert doc1.modified is True
    # Unsaved item cleanly returns to its pre-command unmodified state
    assert item2.modified is False
    assert doc2.modified is False


@pytest.mark.unit
@pytest.mark.command
def test_batch_translate_command_undo_redo_and_pruning():
    doc1 = SubtitleDocument(format=SubtitleFormat.SRT)
    doc1.entries = [_make_entry(1, 0, 1000, "One")]
    item1 = _DummyBatchItem(document=doc1, modified=False, file_path="/tmp/ep1.srt")

    doc2 = SubtitleDocument(format=SubtitleFormat.ASS)
    doc2.styles = [ASSStyle(name="Default", encoding=1)]
    doc2.entries = [_make_entry(1, 0, 1000, "Two", style="Default")]
    item2 = _DummyBatchItem(document=doc2, modified=False, file_path="/tmp/ep2.ass")

    res1 = TranslationRunResult(translations={0: "واحد"})
    res2 = TranslationRunResult(translations={0: "اثنان"}, rtl_style_names=["Default"])

    cmd = BatchTranslateCommand([(item1, res1), (item2, res2)])
    assert cmd.changed is True
    assert cmd.changed_count == 2
    assert cmd.applied_count == 2
    assert cmd.references_item(item1) is True
    assert cmd.references_item(item2) is True
    assert "2 files" in cmd.description()

    cm = CommandManager()
    cm.execute(cmd)
    assert doc1.entries[0].text == "واحد"
    assert doc2.entries[0].text == "اثنان"
    assert doc2.styles[0].encoding == -1
    assert item1.modified is True
    assert item2.modified is True

    assert cm.undo() is True
    assert doc1.entries[0].text == "One"
    assert doc2.entries[0].text == "Two"
    assert doc2.styles[0].encoding == 1
    assert item1.modified is False
    assert item2.modified is False

    assert cm.redo() is True
    assert doc1.entries[0].text == "واحد"
    assert doc2.entries[0].text == "اثنان"

    # Removing item1 from batch snapshots leaves item2 intact
    assert cmd.remove_item_snapshots([item1]) is True
    assert cmd.changed_count == 1
    assert cmd.references_item(item1) is False
    assert cmd.references_item(item2) is True

    # prune_batch_history recognizes BatchTranslateCommand via _commands
    prune_batch_history(cm, [item2])
    assert cm.can_undo() is False


# ---------------------------------------------------------------------------
# Preferences & Filename helper
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_preferences_translation_settings_roundtrip_and_no_api_key(tmp_path):
    cfg_dir = str(tmp_path / "gsub")
    prefs = AppPreferences(
        translation_settings=TranslationSettings(
            provider="gemini",
            source_language="ja",
            target_language="ar",
            gemini_model="gemini-2.5-pro",
            batch_size=15,
            timeout_seconds=90,
            skip_comments=False,
            apply_rtl_polish=True,
            custom_instructions="Keep honorifics.",
            glossary="Sensei = أستاذ",
        )
    )
    save_preferences(prefs, cfg_dir)

    with open(os.path.join(cfg_dir, "config.json"), "r", encoding="utf-8") as f:
        raw = json.load(f)
    assert raw["translation_settings"]["provider"] == "gemini"
    assert raw["translation_settings"]["target_language"] == "ar"
    assert "api_key" not in raw["translation_settings"]
    assert "translation_settings" not in raw["preferences"]

    loaded = load_preferences(cfg_dir)
    assert loaded == prefs
    assert loaded.translation_settings.glossary == "Sensei = أستاذ"

    # Damaged translation_settings in dict falls back cleanly without crashing
    damaged = AppPreferences.from_dict({"translation_settings": "not-a-dict"})
    assert damaged.translation_settings == TranslationSettings()


@pytest.mark.unit
def test_suggest_translated_filename():
    assert suggest_translated_filename("movie.en.srt", "ar", SubtitleFormat.SRT) == "movie.ar.srt"
    assert suggest_translated_filename("movie.srt", "ar", SubtitleFormat.SRT) == "movie.ar.srt"
    assert suggest_translated_filename(None, "ar", SubtitleFormat.SRT) == "subtitles.ar.srt"
    assert (
        suggest_translated_filename("/home/user/show.zh-Hans.ass", "fr", SubtitleFormat.ASS)
        == "show.fr.ass"
    )
    # Non-language dotted suffixes (year, resolution, etc.) are preserved
    assert (
        suggest_translated_filename("movie.2024.srt", "ar", SubtitleFormat.SRT)
        == "movie.2024.ar.srt"
    )
    assert (
        suggest_translated_filename("episode.720p.vtt", "es", SubtitleFormat.VTT)
        == "episode.720p.es.vtt"
    )
    assert (
        suggest_translated_filename("movie.eng.ssa", "de", SubtitleFormat.SSA)
        == "movie.de.ssa"
    )
