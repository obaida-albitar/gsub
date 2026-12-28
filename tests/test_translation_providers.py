"""Dedicated unit tests for Part 2 translation provider hardening and edge cases."""

from __future__ import annotations

import http.client
import io
import json
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from gsub.translation import (
    AuthError,
    CueInput,
    DeepLProvider,
    GeminiProvider,
    GoogleFreeProvider,
    LibreTranslateProvider,
    NetworkError,
    OpenAICompatProvider,
    ProviderResponseError,
    RateLimitError,
    TranslationCancelledError,
    TranslationSettings,
)
import gsub.translation.providers as providers_mod


class _FakeHTTPResponse:
    def __init__(self, payload, status: int = 200):
        if isinstance(payload, (dict, list)):
            self._data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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
    raw = (
        json.dumps(body, ensure_ascii=False).encode("utf-8")
        if isinstance(body, dict)
        else body.encode("utf-8")
    )
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs=headers or {},
        fp=io.BytesIO(raw),
    )


# ---------------------------------------------------------------------------
# #1 — SafeRedirectHandler, URL & header validation, HTTPException/ValueError
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_safe_redirect_handler_blocks_downgrade_and_non_http_schemes():
    handler = providers_mod.SafeRedirectHandler()
    https_req = urllib.request.Request(
        "https://api.example.com/v1/models",
        headers={"Authorization": "Bearer sk-secret", "x-goog-api-key": "gem-secret"},
        method="GET",
    )

    # HTTPS -> HTTP downgrade is blocked
    with pytest.raises(urllib.error.URLError, match="HTTPS to HTTP"):
        handler.redirect_request(
            https_req, io.BytesIO(b""), 302, "Found", {}, "http://api.example.com/v1/models"
        )

    # Non-http/https schemes are blocked both in redirect_request and http_error_302
    for bad_url in (
        "ftp://evil.example.com/payload",
        "file:///etc/passwd",
        "gopher://evil.example.com/",
        "javascript:alert(1)",
    ):
        with pytest.raises(urllib.error.URLError, match="disallowed URL scheme"):
            handler.redirect_request(
                https_req, io.BytesIO(b""), 302, "Found", {}, bad_url
            )
        with pytest.raises(urllib.error.URLError, match="disallowed URL scheme"):
            handler.http_error_302(
                https_req, io.BytesIO(b""), 302, "Found", {"Location": bad_url}
            )


@pytest.mark.unit
def test_safe_redirect_handler_strips_credentials_on_origin_change_and_keeps_same_origin():
    handler = providers_mod.SafeRedirectHandler()

    def _make_req(url: str = "https://api.example.com/v1/models") -> urllib.request.Request:
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": "Bearer sk-secret",
                "X-Goog-Api-Key": "gem-secret",
                "User-Agent": "Gsub/1.0",
            },
            method="GET",
        )
        req.add_unredirected_header("Authorization", "Bearer unredir-secret")
        req.add_unredirected_header("x-goog-api-key", "gem-unredir-secret")
        return req

    # Same origin (different path) keeps credentials
    same_path = handler.redirect_request(
        _make_req(), io.BytesIO(b""), 302, "Found", {}, "https://api.example.com/v2/models"
    )
    assert same_path is not None
    same_hdrs = {k.lower(): v for k, v in same_path.headers.items()}
    assert same_hdrs["authorization"] == "Bearer sk-secret"
    assert same_hdrs["x-goog-api-key"] == "gem-secret"

    # Same origin with explicit default port 443 keeps credentials
    same_port = handler.redirect_request(
        _make_req(),
        io.BytesIO(b""),
        302,
        "Found",
        {},
        "https://API.EXAMPLE.COM:443/v2/models",
    )
    assert same_port is not None
    same_port_hdrs = {k.lower(): v for k, v in same_port.headers.items()}
    assert same_port_hdrs["authorization"] == "Bearer sk-secret"
    assert same_port_hdrs["x-goog-api-key"] == "gem-secret"

    # Cross-host strips Authorization and x-goog-api-key across headers and unredirected_hdrs
    cross_host = handler.redirect_request(
        _make_req(), io.BytesIO(b""), 302, "Found", {}, "https://evil.example.com/steal"
    )
    assert cross_host is not None
    assert "authorization" not in {k.lower() for k in cross_host.headers}
    assert "x-goog-api-key" not in {k.lower() for k in cross_host.headers}
    assert "authorization" not in {k.lower() for k in cross_host.unredirected_hdrs}
    assert "x-goog-api-key" not in {k.lower() for k in cross_host.unredirected_hdrs}
    assert {k.lower() for k in cross_host.headers} >= {"user-agent"}

    # Cross-port strips credentials
    cross_port = handler.redirect_request(
        _make_req(), io.BytesIO(b""), 302, "Found", {}, "https://api.example.com:8443/v1"
    )
    assert cross_port is not None
    assert "authorization" not in {k.lower() for k in cross_port.headers}
    assert "x-goog-api-key" not in {k.lower() for k in cross_port.headers}

    # HTTP -> HTTPS changes origin (scheme + port), so credentials are stripped
    upgrade = handler.redirect_request(
        _make_req("http://api.example.com/v1"),
        io.BytesIO(b""),
        301,
        "Moved",
        {},
        "https://api.example.com/v1",
    )
    assert upgrade is not None
    assert "authorization" not in {k.lower() for k in upgrade.headers}
    assert "x-goog-api-key" not in {k.lower() for k in upgrade.headers}


@pytest.mark.unit
def test_http_request_uses_safe_redirect_opener_end_to_end(monkeypatch):
    """Exercise SafeRedirectHandler through OpenerDirector inside _http_request."""
    assert any(
        isinstance(h, providers_mod.SafeRedirectHandler)
        for h in providers_mod._HTTP_OPENER.handlers
    )

    seen_requests: list[urllib.request.Request] = []

    class _MockHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            seen_requests.append(req)
            if req.full_url == "https://origin.test/start":
                headers = http.client.HTTPMessage()
                headers["Location"] = "https://other.test/final"
                return self.parent.error(
                    "https", req, io.BytesIO(b""), 302, "Found", headers
                )
            if req.full_url == "https://origin.test/downgrade":
                headers = http.client.HTTPMessage()
                headers["Location"] = "http://origin.test/insecure"
                return self.parent.error(
                    "https", req, io.BytesIO(b""), 302, "Found", headers
                )
            if req.full_url == "https://origin.test/ftp":
                headers = http.client.HTTPMessage()
                headers["Location"] = "ftp://other.test/file"
                return self.parent.error(
                    "https", req, io.BytesIO(b""), 302, "Found", headers
                )
            resp = urllib.response.addinfourl(
                io.BytesIO(b'{"ok": true}'), http.client.HTTPMessage(), req.full_url, 200
            )
            resp.msg = "OK"
            return resp

    opener = urllib.request.build_opener(
        providers_mod.SafeRedirectHandler(), _MockHTTPSHandler()
    )
    monkeypatch.setattr(providers_mod, "_HTTP_OPENER", opener)

    body = providers_mod._http_request(
        "https://origin.test/start",
        headers={
            "Authorization": "Bearer sk-top-secret",
            "x-goog-api-key": "gem-top-secret",
        },
        max_retries=0,
    )
    assert json.loads(body.decode("utf-8")) == {"ok": True}
    assert len(seen_requests) == 2
    final_hdrs = {k.lower(): v for k, v in seen_requests[1].header_items()}
    assert "authorization" not in final_hdrs
    assert "x-goog-api-key" not in final_hdrs

    with pytest.raises(NetworkError, match="HTTPS to HTTP"):
        providers_mod._http_request("https://origin.test/downgrade", max_retries=0)

    with pytest.raises(NetworkError, match="disallowed URL scheme"):
        providers_mod._http_request("https://origin.test/ftp", max_retries=0)


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "ftp://example.com",
        "http://",
        "http://:8080",
        "https:///v1",
        "http://example.com:abc",
        "http://example.com:99999",
        "http://example.com:0",
        "https://example.com/v1\r\nX-Injected: 1",
        "https://example.com/v1\n",
        "https://example.com/v1\x00",
        "https://example.com/v1\x1f",
        "https://example.com/v1\x7f",
    ],
)
def test_validate_http_url_rejects_malformed_and_control_chars(bad_url):
    with pytest.raises(ProviderResponseError):
        providers_mod._validate_http_url(bad_url, "test URL")


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_key",
    [
        "sk-secret-token\r\nX-Injected: evil",
        "sk-secret-token\n",
        "sk-secret-token\x00null",
        "sk-secret-token\x1fctrl",
        "sk-secret-token\x7fdel",
        "sk-secret-token-مفتاح",
    ],
)
def test_invalid_api_key_raises_auth_error_without_leaking_key(bad_key, monkeypatch):
    called = {"n": 0}

    def _must_not_call(*args, **kwargs):
        called["n"] += 1
        raise AssertionError("HTTP transport must not be called for invalid API key")

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _must_not_call)
    cue = [CueInput(index=0, text="Hello")]

    # OpenAI-compatible
    oa = OpenAICompatProvider()
    oa_settings = TranslationSettings(provider="openai_compat", openai_preset="openai")
    with pytest.raises(AuthError) as exc_info:
        oa.translate_batch(cue, oa_settings, bad_key)
    assert str(exc_info.value) == "API key contains invalid characters."
    assert "sk-secret-token" not in str(exc_info.value)

    ok, msg = oa.test_connection(oa_settings, bad_key)
    assert ok is False
    assert msg == "API key contains invalid characters."
    assert "sk-secret-token" not in msg

    # Gemini
    gem = GeminiProvider()
    gem_settings = TranslationSettings(provider="gemini")
    with pytest.raises(AuthError) as exc_info:
        gem.translate_batch(cue, gem_settings, bad_key)
    assert str(exc_info.value) == "API key contains invalid characters."
    assert "sk-secret-token" not in str(exc_info.value)

    ok, msg = gem.test_connection(gem_settings, bad_key)
    assert ok is False
    assert "sk-secret-token" not in msg

    # DeepL
    dl = DeepLProvider()
    dl_settings = TranslationSettings(provider="deepl")
    with pytest.raises(AuthError) as exc_info:
        dl.translate_batch(cue, dl_settings, bad_key)
    assert str(exc_info.value) == "API key contains invalid characters."
    assert "sk-secret-token" not in str(exc_info.value)

    # Direct _http_request with tainted Authorization or x-goog-api-key header
    with pytest.raises(AuthError) as exc_info:
        providers_mod._http_request(
            "https://api.example.com/v1",
            headers={"Authorization": f"Bearer {bad_key}"},
            max_retries=0,
        )
    assert str(exc_info.value) == "API key contains invalid characters."
    assert "sk-secret-token" not in str(exc_info.value)

    assert called["n"] == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    "exc_to_raise",
    [
        http.client.IncompleteRead(b"partial"),
        http.client.BadStatusLine("HTTP/1.1 ???"),
        http.client.InvalidURL("bad url"),
    ],
)
def test_http_request_maps_http_exceptions_to_network_error(exc_to_raise, monkeypatch):
    monkeypatch.setattr(
        providers_mod.urllib.request,
        "urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(exc_to_raise),
    )
    with pytest.raises(NetworkError):
        providers_mod._http_request("https://api.example.com/v1", max_retries=0)


@pytest.mark.unit
def test_http_request_catches_value_error_without_leaking_secrets(monkeypatch):
    secret = "sk-never-leak-this-secret-999"

    def _raise_value_error(req, timeout=None):
        raise ValueError(f"Invalid header value b'Bearer {secret}\\r\\n'")

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _raise_value_error)
    with pytest.raises(ProviderResponseError) as exc_info:
        providers_mod._http_request(
            "https://api.example.com/v1",
            headers={"Authorization": f"Bearer {secret}"},
            max_retries=0,
        )
    assert secret not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


# ---------------------------------------------------------------------------
# #4 & #8 & #12 — DeepL sub-chunking, HTTP 456, and XML non_splitting_tags
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_deepl_subchunks_by_50_text_limit_and_100kib_body_budget(monkeypatch):
    monkeypatch.setattr(providers_mod, "_RETRY_BASE_DELAY", 0.0)
    provider = DeepLProvider()
    settings = TranslationSettings(
        provider="deepl",
        source_language="en",
        target_language="de",
        batch_size=100,
    )

    # 1) 120 cues -> sub-chunked into [50, 50, 20] preserving indices & order
    cues_120 = [CueInput(index=i * 2, text=f"Line {i}") for i in range(120)]
    request_sizes: list[int] = []

    def _fake_urlopen(req, timeout=None):
        raw = req.data
        assert len(raw) <= 100 * 1024
        body = json.loads(raw.decode("utf-8"))
        request_sizes.append(len(body["text"]))
        return _FakeHTTPResponse(
            {"translations": [{"text": f"DE:{t}"} for t in body["text"]]}
        )

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _fake_urlopen)
    out = provider.translate_batch(cues_120, settings, "deepl-key:fx")
    assert request_sizes == [50, 50, 20]
    assert len(out) == 120
    assert out[0] == "DE:Line 0"
    assert out[238] == "DE:Line 119"

    # 2) Multi-byte cues exceeding 100 KiB total split under ~100 KiB each
    big_text = "あ" * 10000  # 30,000 UTF-8 bytes per cue
    cues_big = [CueInput(index=i, text=f"{i}:{big_text}") for i in range(5)]
    body_byte_sizes: list[int] = []

    def _fake_big_urlopen(req, timeout=None):
        body_byte_sizes.append(len(req.data))
        body = json.loads(req.data.decode("utf-8"))
        return _FakeHTTPResponse(
            {"translations": [{"text": t} for t in body["text"]]}
        )

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _fake_big_urlopen)
    out_big = provider.translate_batch(cues_big, settings, "deepl-key:fx")
    assert len(body_byte_sizes) >= 2
    assert all(sz <= 100 * 1024 for sz in body_byte_sizes)
    assert set(out_big.keys()) == {0, 1, 2, 3, 4}

    # 3) Single huge cue (> 100 KiB) sends cleanly as a 1-cue chunk without infinite loop
    huge_cue = CueInput(index=7, text="X" * (120 * 1024))
    seen_huge: list[int] = []

    def _fake_huge(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        seen_huge.append(len(body["text"]))
        return _FakeHTTPResponse({"translations": [{"text": "OK"}]})

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _fake_huge)
    assert provider.translate_batch(
        [CueInput(index=6, text="Small"), huge_cue, CueInput(index=8, text="After")],
        settings,
        "deepl-key:fx",
    ) == {6: "OK", 7: "OK", 8: "OK"}
    assert seen_huge == [1, 1, 1]


@pytest.mark.unit
def test_deepl_subchunks_check_cancel_event_between_chunks(monkeypatch):
    provider = DeepLProvider()
    settings = TranslationSettings(provider="deepl", target_language="de")
    cues = [CueInput(index=i, text=f"Line {i}") for i in range(60)]
    cancel = threading.Event()
    calls = {"n": 0}

    def _cancel_after_first(req, timeout=None):
        calls["n"] += 1
        body = json.loads(req.data.decode("utf-8"))
        cancel.set()
        return _FakeHTTPResponse(
            {"translations": [{"text": t} for t in body["text"]]}
        )

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _cancel_after_first)
    with pytest.raises(TranslationCancelledError):
        provider.translate_batch(cues, settings, "deepl-key:fx", cancel_event=cancel)
    assert calls["n"] == 1


@pytest.mark.unit
def test_deepl_http_456_maps_to_rate_limit_error_without_retries(monkeypatch):
    monkeypatch.setattr(providers_mod, "_RETRY_BASE_DELAY", 0.0)
    provider = DeepLProvider()
    settings = TranslationSettings(provider="deepl", target_language="de")
    calls = {"n": 0}

    def _raise_456(req, timeout=None):
        calls["n"] += 1
        raise _make_http_error(456, {"message": "Quota exceeded"})

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _raise_456)
    with pytest.raises(RateLimitError, match="456"):
        provider.translate_batch([CueInput(index=0, text="Hello")], settings, "deepl-key:fx")
    assert calls["n"] == 1


@pytest.mark.unit
def test_deepl_xml_mode_sets_outline_detection_false_and_non_splitting_tags(monkeypatch):
    provider = DeepLProvider()
    settings = TranslationSettings(provider="deepl", target_language="de")
    captured_payloads: list[dict] = []

    def _fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        captured_payloads.append(body)
        return _FakeHTTPResponse(
            {
                "translations": [
                    {"text": "<t0/>Hallo &amp; Tschüss<t1/>"},
                    {"text": "<gt0/>Welt<gt2/>"},
                ]
            }
        )

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _fake_urlopen)
    cues = [
        CueInput(index=0, text="<t0/>Hello & Bye<t1/>"),
        CueInput(index=1, text="<gt0/>World<gt2/>"),
    ]
    out = provider.translate_batch(cues, settings, "deepl-key:fx")
    assert out == {0: "<t0/>Hallo & Tschüss<t1/>", 1: "<gt0/>Welt<gt2/>"}

    payload = captured_payloads[0]
    assert payload["tag_handling"] == "xml"
    assert payload["outline_detection"] is False
    assert payload["non_splitting_tags"] == ["gt0", "gt2", "t0", "t1"]
    assert payload["text"] == ["<t0/>Hello &amp; Bye<t1/>", "<gt0/>World<gt2/>"]


@pytest.mark.unit
def test_deepl_xml_mode_escapes_literal_open_tags_and_excludes_from_non_splitting_tags(
    monkeypatch,
):
    provider = DeepLProvider()
    settings = TranslationSettings(provider="deepl", target_language="de")
    captured_payloads: list[dict] = []

    def _fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        captured_payloads.append(body)
        return _FakeHTTPResponse(
            {"translations": [{"text": text} for text in body["text"]]}
        )

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _fake_urlopen)

    # Collision-safe markup placeholders <gt0/>/<gt1/> alongside literal <t0>
    cues_collision = [
        CueInput(index=0, text="Press <t0> <gt0/>or<gt1/>wait"),
    ]
    out_collision = provider.translate_batch(cues_collision, settings, "deepl-key:fx")
    assert out_collision == {0: "Press <t0> <gt0/>or<gt1/>wait"}
    assert captured_payloads[0]["text"] == ["Press &lt;t0&gt; <gt0/>or<gt1/>wait"]
    assert captured_payloads[0]["outline_detection"] is False
    assert captured_payloads[0]["non_splitting_tags"] == ["gt0", "gt1"]

    # Plain text with literal <t0> and no active placeholders omits non_splitting_tags
    out_plain = provider.translate_batch(
        [CueInput(index=1, text="Press <t0>")], settings, "deepl-key:fx"
    )
    assert out_plain == {1: "Press <t0>"}
    assert captured_payloads[1]["text"] == ["Press &lt;t0&gt;"]
    assert captured_payloads[1]["outline_detection"] is False
    assert "non_splitting_tags" not in captured_payloads[1]


# ---------------------------------------------------------------------------
# #5 — LLM JSON extraction & Gemini 2.5 thinking parts
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_extract_json_preserves_valid_json_containing_code_fences():
    raw = json.dumps(
        {
            "translations": [
                {"id": 0, "text": "Run ```python\nprint('hi')\n``` now"},
                {"id": 1, "text": "Done"},
            ]
        }
    )
    parsed = providers_mod._extract_json_value(raw)
    assert isinstance(parsed, dict)
    assert parsed["translations"][0]["text"] == "Run ```python\nprint('hi')\n``` now"
    assert providers_mod._parse_llm_translations(raw, {0, 1}) == {
        0: "Run ```python\nprint('hi')\n``` now",
        1: "Done",
    }


@pytest.mark.unit
def test_extract_json_skips_unrelated_prose_arrays_and_objects():
    raw = (
        'Sure! Translating cues [0, 1] with settings {"lang": "es"}:\n'
        '{"translations": [{"id": 0, "text": "Hola"}, {"id": 1, "text": "Mundo"}]}\n'
        "Hope that helps!"
    )
    parsed = providers_mod._extract_json_value(raw)
    assert isinstance(parsed, dict)
    assert "translations" in parsed
    assert providers_mod._parse_llm_translations(raw, {0, 1}) == {
        0: "Hola",
        1: "Mundo",
    }


@pytest.mark.unit
def test_gemini_extract_content_skips_thought_parts_with_fallback():
    # Skips thought=True when non-thought text parts exist
    data_mixed = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"thought": True, "text": "Let me analyze cues [0, 1]..."},
                        {
                            "thought": False,
                            "text": json.dumps(
                                {"translations": [{"id": 0, "text": "Bonjour"}]}
                            ),
                        },
                    ]
                }
            }
        ]
    }
    extracted = GeminiProvider._extract_content(data_mixed)
    assert "analyze" not in extracted
    assert providers_mod._parse_llm_translations(extracted, {0}) == {0: "Bonjour"}

    # Fallback if all parts are marked thought=True
    data_all_thought = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "thought": True,
                            "text": json.dumps(
                                {"translations": [{"id": 0, "text": "Fallback"}]}
                            ),
                        }
                    ]
                }
            }
        ]
    }
    extracted_fb = GeminiProvider._extract_content(data_all_thought)
    assert providers_mod._parse_llm_translations(extracted_fb, {0}) == {0: "Fallback"}


# ---------------------------------------------------------------------------
# #11 — OpenAICompatProvider reasoning models (o1/o3/o4-mini/gpt-5)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_openai_compat_reasoning_model_strips_temperature_and_response_format(monkeypatch):
    provider = OpenAICompatProvider()
    settings = TranslationSettings(
        provider="openai_compat",
        openai_preset="openai",
        openai_model="o3",
        target_language="fr",
    )
    cues = [CueInput(index=0, text="Hello")]

    # Case 1: Model rejects `temperature` (keeps `response_format`)
    seen_payloads: list[dict] = []

    def _reject_temp(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        seen_payloads.append(body)
        if "temperature" in body:
            raise _make_http_error(
                400,
                {"error": {"message": "Unsupported value: 'temperature' does not support 0.2"}},
            )
        return _FakeHTTPResponse(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"translations": [{"id": 0, "text": "Bonjour"}]}
                            )
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _reject_temp)
    assert provider.translate_batch(cues, settings, "sk-key") == {0: "Bonjour"}
    assert len(seen_payloads) == 2
    assert "temperature" in seen_payloads[0]
    assert "temperature" not in seen_payloads[1]
    assert "response_format" in seen_payloads[1]

    # Case 2: Model rejects BOTH `temperature` and `response_format` progressively
    seen_both: list[dict] = []

    def _reject_both(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        seen_both.append(body)
        if "temperature" in body:
            raise _make_http_error(400, "temperature not supported")
        if "response_format" in body:
            raise _make_http_error(400, "response_format not supported")
        return _FakeHTTPResponse(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"translations": [{"id": 0, "text": "Salut"}]}
                            )
                        }
                    }
                ]
            }
        )

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _reject_both)
    assert provider.translate_batch(cues, settings, "sk-key") == {0: "Salut"}
    assert len(seen_both) == 3
    assert "temperature" not in seen_both[2]
    assert "response_format" not in seen_both[2]


@pytest.mark.unit
def test_openai_compat_test_connection_fallback_omits_max_tokens(monkeypatch):
    provider = OpenAICompatProvider()
    settings = TranslationSettings(
        provider="openai_compat",
        openai_preset="openai",
        openai_model="gpt-5",
    )
    chat_payloads: list[dict] = []

    def _fake_urlopen(req, timeout=None):
        if req.full_url.endswith("/models"):
            raise _make_http_error(404, "Not found")
        body = json.loads(req.data.decode("utf-8"))
        chat_payloads.append(body)
        if "max_tokens" in body:
            raise _make_http_error(
                400,
                "Unsupported parameter: 'max_tokens' is not supported with this model.",
            )
        return _FakeHTTPResponse({"choices": [{"message": {"content": "OK"}}]})

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _fake_urlopen)
    ok, msg = provider.test_connection(settings, "sk-key")
    assert ok is True
    assert "gpt-5" in msg
    assert len(chat_payloads) == 1
    assert "max_tokens" not in chat_payloads[0]


# ---------------------------------------------------------------------------
# #13 — GoogleFreeProvider whitespace, marker collisions, and empty response
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_google_free_split_by_markers_strips_spaces_around_newlines():
    assert GoogleFreeProvider._split_by_markers(
        "Hallo \n [7391000] \n Welt", [7391000]
    ) == ["Hallo", "Welt"]
    assert GoogleFreeProvider._split_by_markers(
        "One \t\r\n [7391000] \r\n\t Two \n [7391001] \n Three",
        [7391000, 7391001],
    ) == ["One", "Two", "Three"]


@pytest.mark.unit
def test_google_free_choose_marker_base_checks_all_chunk_markers():
    base0 = providers_mod._GOOGLE_MARKER_BASE
    cues = [
        CueInput(index=0, text="Normal line"),
        CueInput(index=1, text=f"Ticket number {base0 + 1} confirmed"),
        CueInput(index=2, text="End line"),
    ]
    chosen = GoogleFreeProvider._choose_marker_base(cues)
    assert chosen > base0
    for i in range(len(cues)):
        assert str(chosen + i) not in "\n".join(c.text for c in cues)


@pytest.mark.unit
def test_google_free_translate_raw_raises_on_empty_segments_for_non_empty_input(monkeypatch):
    provider = GoogleFreeProvider()
    settings = TranslationSettings(provider="google_free", target_language="de")

    # Empty data[0] list
    monkeypatch.setattr(
        providers_mod.urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeHTTPResponse([[], None, "en"]),
    )
    with pytest.raises(ProviderResponseError, match="empty response"):
        provider.translate_batch([CueInput(index=0, text="Hello")], settings)

    # Segments with non-string first element
    monkeypatch.setattr(
        providers_mod.urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeHTTPResponse([[[None, "Hello"]], None, "en"]),
    )
    with pytest.raises(ProviderResponseError, match="empty response"):
        provider.translate_batch([CueInput(index=0, text="Hello")], settings)


# ---------------------------------------------------------------------------
# #14 — LibreTranslateProvider.test_connection validation & API key check
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_libretranslate_test_connection_validates_languages_list_and_api_key(monkeypatch):
    provider = LibreTranslateProvider()
    settings = TranslationSettings(
        provider="libretranslate",
        libretranslate_url="http://localhost:5000",
        source_language="en",
        target_language="es",
    )

    # Non-list /languages payload returns (False, ...)
    monkeypatch.setattr(
        providers_mod.urllib.request,
        "urlopen",
        lambda req, timeout=None: _FakeHTTPResponse({"status": "not a list"}),
    )
    ok, msg = provider.test_connection(settings, "")
    assert ok is False
    assert "/languages" in msg

    # Non-empty API key triggers /translate verification; invalid key fails
    seen_endpoints: list[str] = []

    def _reject_invalid_key(req, timeout=None):
        seen_endpoints.append(req.full_url)
        if req.full_url.endswith("/languages"):
            return _FakeHTTPResponse([{"code": "en"}, {"code": "es"}])
        body = json.loads(req.data.decode("utf-8"))
        assert body["api_key"] == "bad-lt-key"
        raise _make_http_error(403, {"error": "Invalid API key"})

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _reject_invalid_key)
    ok, msg = provider.test_connection(settings, "bad-lt-key")
    assert ok is False
    assert "Invalid API key" in msg
    assert seen_endpoints == [
        "http://localhost:5000/languages",
        "http://localhost:5000/translate",
    ]

    # Valid API key succeeds after both /languages and /translate
    seen_ok: list[str] = []

    def _accept_valid_key(req, timeout=None):
        seen_ok.append(req.full_url)
        if req.full_url.endswith("/languages"):
            return _FakeHTTPResponse([{"code": "en"}, {"code": "es"}])
        body = json.loads(req.data.decode("utf-8"))
        assert body["api_key"] == "good-lt-key"
        return _FakeHTTPResponse({"translatedText": "Hola"})

    monkeypatch.setattr(providers_mod.urllib.request, "urlopen", _accept_valid_key)
    ok, msg = provider.test_connection(settings, "good-lt-key")
    assert ok is True
    assert "2 languages" in msg
    assert seen_ok == [
        "http://localhost:5000/languages",
        "http://localhost:5000/translate",
    ]
