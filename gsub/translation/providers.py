"""Stdlib-only translation providers (OpenAI-compatible, Gemini, DeepL, LibreTranslate, Google)."""

from __future__ import annotations

from abc import ABC, abstractmethod
import html
import http.client
import json
import logging
import re
import socket
import threading
import time
from typing import Any, Optional
import urllib.error
import urllib.parse
import urllib.request

from gsub.translation.models import (
    AuthError,
    CueInput,
    NetworkError,
    OPENAI_COMPAT_PRESETS,
    PROVIDER_ORDER,
    ProviderResponseError,
    RateLimitError,
    TranslationCancelledError,
    TranslationError,
    TranslationSettings,
    get_language_name,
)

logger = logging.getLogger(__name__)

try:
    from gsub import __version__ as _GSUB_VERSION
except Exception:
    _GSUB_VERSION = "1.0"

_USER_AGENT = f"Gsub/{_GSUB_VERSION} (Subtitle Editor)"
_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
_RETRY_BASE_DELAY = 1.0
_MAX_RETRY_DELAY = 10.0
_LOCALHOST_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_XML_PLACEHOLDER_SPLIT_RE = re.compile(r"(<[a-zA-Z]+\d+/>)")
_XML_PLACEHOLDER_TAG_NAME_RE = re.compile(r"<([a-zA-Z]+\d+)/>")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SENSITIVE_HEADER_NAMES = frozenset({"authorization", "x-goog-api-key"})

_DEEPL_MAX_TEXTS = 50
_DEEPL_MAX_BODY_BYTES = 100 * 1024

_GOOGLE_FREE_ENDPOINT = "https://translate.googleapis.com/translate_a/single"
_GOOGLE_URL_BUDGET = 1500
_GOOGLE_MARKER_BASE = 7391000

_DEEPL_TARGET_MAP: dict[str, str] = {
    "en": "EN-US",
    "en-us": "EN-US",
    "en-gb": "EN-GB",
    "pt": "PT-BR",
    "pt-br": "PT-BR",
    "pt-pt": "PT-PT",
    "zh": "ZH-HANS",
    "zh-hans": "ZH-HANS",
    "zh-cn": "ZH-HANS",
    "zh-hant": "ZH-HANT",
    "zh-tw": "ZH-HANT",
    "no": "NB",
    "nb": "NB",
    "iw": "HE",
    "he": "HE",
}

_DEEPL_SOURCE_MAP: dict[str, str] = {
    "en-us": "EN",
    "en-gb": "EN",
    "pt-br": "PT",
    "pt-pt": "PT",
    "zh-hans": "ZH",
    "zh-hant": "ZH",
    "zh-cn": "ZH",
    "zh-tw": "ZH",
    "no": "NB",
    "iw": "HE",
}

_LIBRETRANSLATE_LANG_MAP: dict[str, str] = {
    "auto": "auto",
    "zh-hans": "zh",
    "zh-cn": "zh",
    "zh-hant": "zt",
    "zh-tw": "zt",
    "pt-br": "pt",
    "pt-pt": "pt",
    "iw": "he",
    "no": "nb",
}

_GOOGLE_LANG_MAP: dict[str, str] = {
    "auto": "auto",
    "zh-hans": "zh-CN",
    "zh-hant": "zh-TW",
}


def _check_cancelled(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TranslationCancelledError("Translation cancelled.")


def _sleep_cancelable(seconds: float, cancel_event: Optional[threading.Event]) -> None:
    if seconds <= 0:
        _check_cancelled(cancel_event)
        return
    if cancel_event is not None:
        if cancel_event.wait(timeout=seconds):
            raise TranslationCancelledError("Translation cancelled.")
    else:
        time.sleep(seconds)


def _validate_http_url(url: str, label: str) -> str:
    raw = url if isinstance(url, str) else ""
    if _CONTROL_CHAR_RE.search(raw):
        raise ProviderResponseError(
            f"Invalid {label}: URL contains invalid control characters."
        )
    cleaned = raw.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ProviderResponseError(f"Invalid {label}: invalid port in URL.") from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ProviderResponseError(f"Invalid {label}: expected an http(s) URL.")
    if port is not None and not (1 <= port <= 65535):
        raise ProviderResponseError(f"Invalid {label}: invalid port in URL.")
    return cleaned


def _validate_api_key(api_key: str) -> str:
    """Validate and strip an API key without ever echoing its value in errors."""
    raw = api_key if isinstance(api_key, str) else ""
    if _CONTROL_CHAR_RE.search(raw):
        raise AuthError("API key contains invalid characters.")
    cleaned = raw.strip()
    try:
        cleaned.encode("latin-1")
    except UnicodeEncodeError:
        raise AuthError("API key contains invalid characters.") from None
    return cleaned


def _validate_outbound_headers(headers: dict[str, str]) -> None:
    """Validate HTTP header names and values before urllib/http.client processes them."""
    for name, value in headers.items():
        if not isinstance(name, str) or not name or _CONTROL_CHAR_RE.search(name):
            raise ProviderResponseError("Invalid HTTP header name.")
        if any(ch.isspace() or ch == ":" for ch in name):
            raise ProviderResponseError("Invalid HTTP header name.")
        try:
            name.encode("ascii")
        except UnicodeEncodeError:
            raise ProviderResponseError("Invalid HTTP header name.") from None

        is_sensitive = name.lower() in _SENSITIVE_HEADER_NAMES
        if not isinstance(value, str) or _CONTROL_CHAR_RE.search(value):
            if is_sensitive:
                raise AuthError("API key contains invalid characters.")
            raise ProviderResponseError("HTTP header contains invalid characters.")
        try:
            value.encode("latin-1")
        except UnicodeEncodeError:
            if is_sensitive:
                raise AuthError("API key contains invalid characters.") from None
            raise ProviderResponseError(
                "HTTP header contains invalid characters."
            ) from None


def _url_origin(parsed: urllib.parse.ParseResult) -> tuple[str, str, int]:
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, host, port)


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler blocking scheme downgrades and stripping cross-origin credentials."""

    def http_error_302(self, req, fp, code, msg, headers):
        newurl = None
        if hasattr(headers, "items"):
            for key, val in headers.items():
                low = key.lower()
                if low == "location":
                    newurl = val
                    break
                if low == "uri" and newurl is None:
                    newurl = val
        if newurl is not None:
            if not isinstance(newurl, str) or _CONTROL_CHAR_RE.search(newurl):
                raise urllib.error.URLError("Blocked redirect to invalid URL.")
            urlparts = urllib.parse.urlparse(newurl)
            if urlparts.scheme and urlparts.scheme.lower() not in ("http", "https"):
                raise urllib.error.URLError(
                    f"Blocked redirect to disallowed URL scheme: {urlparts.scheme}"
                )
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not isinstance(newurl, str) or _CONTROL_CHAR_RE.search(newurl):
            raise urllib.error.URLError("Blocked redirect to invalid URL.")

        old_parsed = urllib.parse.urlparse(req.full_url)
        new_parsed = urllib.parse.urlparse(newurl)
        old_scheme = (old_parsed.scheme or "").lower()
        new_scheme = (new_parsed.scheme or "").lower()

        if new_scheme not in ("http", "https"):
            raise urllib.error.URLError(
                f"Blocked redirect to disallowed URL scheme: {new_scheme or 'unknown'}"
            )
        if not new_parsed.hostname:
            raise urllib.error.URLError("Blocked redirect to URL without host.")
        try:
            new_port = new_parsed.port
        except ValueError as exc:
            raise urllib.error.URLError(
                "Blocked redirect to URL with invalid port."
            ) from exc
        if new_port is not None and not (1 <= new_port <= 65535):
            raise urllib.error.URLError("Blocked redirect to URL with invalid port.")

        if old_scheme == "https" and new_scheme == "http":
            raise urllib.error.URLError("Blocked insecure redirect from HTTPS to HTTP.")

        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None

        try:
            same_origin = _url_origin(old_parsed) == _url_origin(new_parsed)
        except ValueError:
            same_origin = False

        if not same_origin:
            for hdr_dict in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(hdr_dict.keys()):
                    if key.lower() in _SENSITIVE_HEADER_NAMES:
                        del hdr_dict[key]

        return new_req


_STDLIB_URLOPEN = urllib.request.urlopen
_HTTP_OPENER = urllib.request.build_opener(SafeRedirectHandler())


def _open_url(req: urllib.request.Request, *, timeout: int):
    # Honor tests that monkeypatch urllib.request.urlopen while using the hardened
    # redirect opener for all normal runtime requests.
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        return urllib.request.urlopen(req, timeout=timeout)
    return _HTTP_OPENER.open(req, timeout=timeout)


def _extract_error_detail(raw_body: str, fallback: str) -> str:
    text = (raw_body or "").strip()
    if not text:
        return fallback
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text[:300]
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("status")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()[:300]
        elif isinstance(err, str) and err.strip():
            return err.strip()[:300]
        msg = parsed.get("message") or parsed.get("detail")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()[:300]
    return text[:300]


def _parse_retry_after(headers: Any) -> Optional[float]:
    if headers is None:
        return None
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not raw:
        return None
    try:
        val = float(str(raw).strip())
        return val if val >= 0 else None
    except ValueError:
        return None


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: int = 60,
    max_retries: int = 2,
    cancel_event: Optional[threading.Event] = None,
) -> bytes:
    """Perform a stdlib HTTP request with cancel-aware retries and typed errors."""
    if not isinstance(url, str) or _CONTROL_CHAR_RE.search(url):
        raise ProviderResponseError("Invalid request URL.")
    parsed_url = urllib.parse.urlparse(url)
    try:
        parsed_port = parsed_url.port
    except ValueError:
        raise ProviderResponseError("Invalid request URL.") from None
    if (
        parsed_url.scheme not in ("http", "https")
        or not parsed_url.netloc
        or not parsed_url.hostname
        or (parsed_port is not None and not (1 <= parsed_port <= 65535))
    ):
        raise ProviderResponseError("Invalid request URL.")

    req_headers = {"User-Agent": _USER_AGENT}
    if headers:
        req_headers.update(headers)
    _validate_outbound_headers(req_headers)

    attempts = max(1, max_retries + 1)
    for attempt in range(attempts):
        _check_cancelled(cancel_event)
        try:
            req = urllib.request.Request(
                url,
                data=body,
                headers=req_headers,
                method=method,
            )
            with _open_url(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                raw_err = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw_err = ""
            detail = _extract_error_detail(raw_err, exc.reason or f"HTTP {status}")
            retry_after = _parse_retry_after(exc.headers)

            if status in (401, 403):
                raise AuthError(f"Authentication failed (HTTP {status}): {detail}") from exc

            if status == 456:
                raise RateLimitError(
                    f"Quota exceeded (HTTP 456): {detail}",
                    retry_after=retry_after,
                ) from exc

            if status in _RETRYABLE_STATUS_CODES:
                if attempt + 1 < attempts:
                    delay = _RETRY_BASE_DELAY * (2**attempt)
                    if retry_after is not None:
                        delay = min(max(retry_after, delay), _MAX_RETRY_DELAY)
                    else:
                        delay = min(delay, _MAX_RETRY_DELAY)
                    logger.debug(
                        "HTTP %d from translation endpoint; retrying in %.2fs",
                        status,
                        delay,
                    )
                    _sleep_cancelable(delay, cancel_event)
                    continue
                if status == 429:
                    raise RateLimitError(
                        f"Rate limit exceeded (HTTP 429): {detail}",
                        retry_after=retry_after,
                    ) from exc
                raise NetworkError(
                    f"Temporary server error (HTTP {status}): {detail}"
                ) from exc

            raise ProviderResponseError(f"HTTP {status}: {detail}") from exc
        except (TimeoutError, socket.timeout) as exc:
            raise NetworkError(f"Request timed out after {timeout}s.") from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise NetworkError(f"Request timed out after {timeout}s.") from exc
            raise NetworkError(f"Network error: {reason}") from exc
        except http.client.HTTPException as exc:
            raise NetworkError(
                f"HTTP error ({exc.__class__.__name__}): {exc}"
            ) from exc
        except OSError as exc:
            raise NetworkError(f"Network error: {exc}") from exc
        except ValueError:
            raise ProviderResponseError("Invalid HTTP request parameters.") from None

    raise NetworkError("Request failed after retries.")


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: Optional[dict[str, str]] = None,
    payload: Optional[Any] = None,
    timeout: int = 60,
    max_retries: int = 2,
    cancel_event: Optional[threading.Event] = None,
) -> Any:
    """Perform an HTTP request and decode a JSON response."""
    req_headers = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    body: Optional[bytes] = None
    if payload is not None:
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    raw = _http_request(
        url,
        method=method,
        headers=req_headers,
        body=body,
        timeout=timeout,
        max_retries=max_retries,
        cancel_event=cancel_event,
    )
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderResponseError("Provider returned invalid JSON.") from exc


def _build_llm_prompts(
    cues: list[CueInput],
    settings: TranslationSettings,
) -> tuple[str, str]:
    """Build structured system and user prompts for LLM subtitle translation."""
    target_name = get_language_name(settings.target_language)
    if settings.source_language == "auto":
        source_desc = "the detected source language"
    else:
        source_name = get_language_name(settings.source_language)
        source_desc = f"{source_name} ({settings.source_language})"

    system_parts = [
        (
            f"You are a professional subtitle translator. Translate every cue in the "
            f"JSON `cues` array from {source_desc} into {target_name} "
            f"({settings.target_language})."
        ),
        (
            "Rules:\n"
            "1. Return ONLY a valid JSON object matching: "
            '{"translations": [{"id": <int>, "text": "<translated text>"}]}.\n'
            "2. Include every cue `id` from `cues` exactly once. Do NOT translate "
            "`context_before` or `context_after`; use them only for context, tone, "
            "gender, and continuity.\n"
            "3. Preserve every inline markup placeholder token such as <t0/>, <t1/>, "
            "<t2/> verbatim and in the right position. Never alter, drop, renumber, "
            "or invent placeholder tags.\n"
            "4. Keep subtitle phrasing concise, natural, and idiomatic. Preserve "
            "explicit line breaks (\\n) when appropriate."
        ),
    ]

    if settings.glossary.strip():
        system_parts.append(
            "Glossary (use these exact translations consistently):\n"
            + settings.glossary.strip()
        )
    if settings.custom_instructions.strip():
        system_parts.append(
            "Additional instructions:\n" + settings.custom_instructions.strip()
        )

    system_prompt = "\n\n".join(system_parts)

    contiguous = all(
        cues[i].index == cues[i - 1].index + 1 for i in range(1, len(cues))
    )
    cue_items: list[dict[str, Any]] = []
    for cue in cues:
        item: dict[str, Any] = {"id": cue.index, "text": cue.text}
        if cue.actor:
            item["actor"] = cue.actor
        if cue.style:
            item["style"] = cue.style
        if not contiguous:
            if cue.context_before:
                item["context_before"] = list(cue.context_before)
            if cue.context_after:
                item["context_after"] = list(cue.context_after)
        cue_items.append(item)

    user_payload: dict[str, Any] = {
        "source_language": settings.source_language,
        "target_language": settings.target_language,
        "cues": cue_items,
    }
    if contiguous and cues:
        if cues[0].context_before:
            user_payload["context_before"] = list(cues[0].context_before)
        if cues[-1].context_after:
            user_payload["context_after"] = list(cues[-1].context_after)

    user_prompt = json.dumps(user_payload, ensure_ascii=False)
    return system_prompt, user_prompt


_NO_FALLBACK = object()


def _extract_translations_mapping(
    data: Any,
    expected_ids: Optional[set[int]] = None,
) -> Optional[dict[int, str]]:
    """Extract ``{cue_id: text}`` from a parsed JSON value, or None if invalid structure."""
    entries: Any = data
    if isinstance(data, dict):
        if "translations" in data:
            entries = data["translations"]
        elif "items" in data:
            entries = data["items"]
        else:
            entries = data

    results: dict[int, str] = {}
    if isinstance(entries, list):
        for item in entries:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            text = item.get("text")
            if raw_id is None or isinstance(raw_id, bool) or not isinstance(text, str):
                continue
            try:
                cue_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if expected_ids is None or cue_id in expected_ids:
                results[cue_id] = text
        return results
    if isinstance(entries, dict):
        for raw_id, text in entries.items():
            if isinstance(raw_id, bool) or not isinstance(text, str):
                continue
            try:
                cue_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if expected_ids is None or cue_id in expected_ids:
                results[cue_id] = text
        return results
    return None


def _extract_json_value(
    raw_text: str,
    *,
    expected_ids: Optional[set[int]] = None,
) -> Any:
    """Parse JSON from an LLM response, tolerating markdown fences and stray prose."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        raise ProviderResponseError("Model returned an empty response.")

    # Try parsing the raw response directly first so valid JSON containing
    # triple-backtick code fences inside translated strings is not corrupted.
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    fallback_obj: Any = _NO_FALLBACK

    for fence in _CODE_FENCE_RE.finditer(cleaned):
        block = fence.group(1).strip()
        if not block:
            continue
        try:
            obj = json.loads(block)
        except json.JSONDecodeError:
            continue
        extracted = _extract_translations_mapping(obj, expected_ids)
        if extracted:
            return obj
        if fallback_obj is _NO_FALLBACK:
            fallback_obj = obj

    # Fallback: scan candidate JSON objects/arrays in prose until finding one that
    # matches the expected translation structure.
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch in "{[":
            try:
                obj, _end = decoder.raw_decode(cleaned, idx)
            except json.JSONDecodeError:
                continue
            extracted = _extract_translations_mapping(obj, expected_ids)
            if extracted:
                return obj
            if fallback_obj is _NO_FALLBACK:
                fallback_obj = obj

    if fallback_obj is not _NO_FALLBACK:
        return fallback_obj

    raise ProviderResponseError("Model returned malformed JSON that could not be parsed.")


def _parse_llm_translations(raw_text: str, expected_ids: set[int]) -> dict[int, str]:
    """Extract ``{cue_id: translated_text}`` from a structured LLM JSON response."""
    data = _extract_json_value(raw_text, expected_ids=expected_ids)
    results = _extract_translations_mapping(data, expected_ids)
    if results is None:
        raise ProviderResponseError("Model JSON response has unexpected structure.")
    if not results:
        raise ProviderResponseError(
            "Model response did not contain any matching translation IDs."
        )
    return results


def _run_llm_with_missing_retries(
    cues: list[CueInput],
    call_fn,
    cancel_event: Optional[threading.Event],
) -> dict[int, str]:
    """Invoke ``call_fn(subset)`` with sub-batch and per-cue retry for omitted IDs."""
    if not cues:
        return {}
    _check_cancelled(cancel_event)

    results = call_fn(cues)
    missing = [cue for cue in cues if cue.index not in results]
    if not missing:
        return results

    # Sub-batch retry if multiple cues were missed (and strictly smaller than original).
    if 1 < len(missing) < len(cues):
        _check_cancelled(cancel_event)
        try:
            sub_res = call_fn(missing)
            results.update(sub_res)
        except (AuthError, RateLimitError, TranslationCancelledError):
            raise
        except TranslationError:
            pass
        missing = [cue for cue in cues if cue.index not in results]

    # Per-cue retry for any remaining omitted cues.
    for cue in missing:
        _check_cancelled(cancel_event)
        try:
            single_res = call_fn([cue])
            if cue.index in single_res:
                results[cue.index] = single_res[cue.index]
        except (AuthError, RateLimitError, TranslationCancelledError):
            raise
        except TranslationError:
            continue

    if not results:
        raise ProviderResponseError("Provider returned no translations for batch.")
    return results


class TranslationProvider(ABC):
    """Abstract interface implemented by all subtitle translation backends."""

    id: str = ""
    display_name: str = ""
    description: str = ""
    supports_context: bool = False
    supports_glossary: bool = False
    supports_formality: bool = False

    @abstractmethod
    def requires_api_key(self, settings: TranslationSettings) -> bool:
        """Return True if an API key must be supplied for ``settings``."""

    @abstractmethod
    def translate_batch(
        self,
        cues: list[CueInput],
        settings: TranslationSettings,
        api_key: str = "",
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict[int, str]:
        """Translate ``cues`` and return a mapping of ``cue.index -> translated_text``."""

    @abstractmethod
    def test_connection(
        self,
        settings: TranslationSettings,
        api_key: str = "",
    ) -> tuple[bool, str]:
        """Verify provider reachability and credentials, returning ``(ok, message)``."""


class OpenAICompatProvider(TranslationProvider):
    """OpenAI-compatible ``/chat/completions`` provider (OpenAI, Ollama, OpenRouter, etc.)."""

    id = "openai_compat"
    display_name = "OpenAI-Compatible"
    description = (
        "OpenAI, Ollama, LM Studio, OpenRouter, DeepSeek, or any custom "
        "OpenAI-compatible endpoint."
    )
    supports_context = True
    supports_glossary = True
    supports_formality = False

    @staticmethod
    def _resolve_base_url(settings: TranslationSettings) -> str:
        preset = OPENAI_COMPAT_PRESETS.get(settings.openai_preset)
        raw = settings.openai_base_url.strip() or (preset.base_url if preset else "")
        return _validate_http_url(raw, "OpenAI-compatible base URL")

    @staticmethod
    def _resolve_model(settings: TranslationSettings) -> str:
        preset = OPENAI_COMPAT_PRESETS.get(settings.openai_preset)
        model = settings.openai_model.strip() or (preset.default_model if preset else "")
        if not model:
            raise ProviderResponseError(
                "Model name is required for the OpenAI-compatible provider."
            )
        return model

    def requires_api_key(self, settings: TranslationSettings) -> bool:
        if settings.openai_preset in ("ollama", "lmstudio"):
            return False
        raw_url = settings.openai_base_url.strip()
        if raw_url:
            host = (urllib.parse.urlparse(raw_url).hostname or "").lower()
            if host in _LOCALHOST_HOSTS:
                return False
        preset = OPENAI_COMPAT_PRESETS.get(settings.openai_preset)
        return preset.requires_key if preset is not None else True

    def _headers(self, base_url: str, api_key: str) -> dict[str, str]:
        headers: dict[str, str] = {}
        cleaned_key = _validate_api_key(api_key)
        if cleaned_key:
            headers["Authorization"] = f"Bearer {cleaned_key}"
        if "openrouter.ai" in base_url.lower():
            headers["X-Title"] = "Gsub"
        return headers

    @staticmethod
    def _extract_content(data: Any) -> str:
        if not isinstance(data, dict):
            raise ProviderResponseError("Unexpected response format from chat endpoint.")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderResponseError("Chat endpoint returned no choices.")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if not isinstance(message, dict):
            raise ProviderResponseError("Chat endpoint response missing message payload.")
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
            return "".join(parts)
        raise ProviderResponseError("Chat endpoint returned empty message content.")

    def _call_chat_batch(
        self,
        cues: list[CueInput],
        settings: TranslationSettings,
        api_key: str,
        cancel_event: Optional[threading.Event],
    ) -> dict[int, str]:
        base_url = self._resolve_base_url(settings)
        model = self._resolve_model(settings)
        system_prompt, user_prompt = _build_llm_prompts(cues, settings)
        endpoint = f"{base_url}/chat/completions"
        headers = self._headers(base_url, api_key)

        payload: dict[str, Any] = {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
        }

        current_payload = dict(payload)
        while True:
            try:
                data = _http_json(
                    endpoint,
                    method="POST",
                    headers=headers,
                    payload=current_payload,
                    timeout=settings.timeout_seconds,
                    cancel_event=cancel_event,
                )
                break
            except ProviderResponseError as exc:
                # Reasoning models (o1/o3/o4-mini/gpt-5) may reject `temperature` and
                # some local/custom servers reject `response_format` with HTTP 400/422.
                msg = str(exc)
                is_param_err = "HTTP 400" in msg or "HTTP 422" in msg
                has_rf = "response_format" in current_payload
                has_temp = "temperature" in current_payload
                if not is_param_err or not (has_rf or has_temp):
                    raise

                low = msg.lower()
                next_payload = dict(current_payload)
                if has_temp and "temperature" in low and "response_format" not in low:
                    next_payload.pop("temperature", None)
                elif has_rf and "response_format" in low and "temperature" not in low:
                    next_payload.pop("response_format", None)
                else:
                    next_payload.pop("response_format", None)
                    next_payload.pop("temperature", None)

                if next_payload == current_payload:
                    raise
                current_payload = next_payload

        content = self._extract_content(data)
        expected_ids = {cue.index for cue in cues}
        return _parse_llm_translations(content, expected_ids)

    def translate_batch(
        self,
        cues: list[CueInput],
        settings: TranslationSettings,
        api_key: str = "",
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict[int, str]:
        if not cues:
            return {}
        cleaned_key = _validate_api_key(api_key)
        if self.requires_api_key(settings) and not cleaned_key:
            raise AuthError("API key is required for the selected OpenAI-compatible preset.")
        return _run_llm_with_missing_retries(
            cues,
            lambda subset: self._call_chat_batch(subset, settings, cleaned_key, cancel_event),
            cancel_event,
        )

    def test_connection(
        self,
        settings: TranslationSettings,
        api_key: str = "",
    ) -> tuple[bool, str]:
        try:
            cleaned_key = _validate_api_key(api_key)
            if self.requires_api_key(settings) and not cleaned_key:
                return False, "API key is required for this preset."
            base_url = self._resolve_base_url(settings)
            model = self._resolve_model(settings)
            headers = self._headers(base_url, cleaned_key)
        except TranslationError as exc:
            return False, str(exc)

        try:
            data = _http_json(
                f"{base_url}/models",
                method="GET",
                headers=headers,
                timeout=min(settings.timeout_seconds, 20),
                max_retries=0,
            )
            models = data.get("data") if isinstance(data, dict) else None
            if isinstance(models, list):
                return True, f"Connected ({len(models)} models available)."
            return True, "Connected successfully."
        except AuthError as exc:
            return False, str(exc)
        except NetworkError as exc:
            return False, str(exc)
        except TranslationError:
            # Fallback to a minimal chat completion when /models is unavailable.
            pass

        try:
            # Omit `max_tokens` so reasoning models (o1/o3/o4-mini/gpt-5) do not reject
            # the request with HTTP 400.
            data = _http_json(
                f"{base_url}/chat/completions",
                method="POST",
                headers=headers,
                payload={
                    "model": model,
                    "messages": [{"role": "user", "content": "Reply with OK"}],
                },
                timeout=min(settings.timeout_seconds, 20),
                max_retries=0,
            )
            _ = self._extract_content(data)
            return True, f"Connected using model {model}."
        except TranslationError as exc:
            return False, str(exc)


class GeminiProvider(TranslationProvider):
    """Google Gemini API provider using ``x-goog-api-key`` header authentication."""

    id = "gemini"
    display_name = "Google Gemini"
    description = (
        "Google Gemini API with structured JSON output, surrounding context, "
        "and glossary support."
    )
    supports_context = True
    supports_glossary = True
    supports_formality = False

    _BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

    @staticmethod
    def _clean_model(settings: TranslationSettings) -> str:
        model = (settings.gemini_model or "gemini-2.5-flash").strip()
        if model.startswith("models/"):
            model = model[len("models/") :]
        return model or "gemini-2.5-flash"

    def requires_api_key(self, settings: TranslationSettings) -> bool:
        return True

    @staticmethod
    def _extract_content(data: Any) -> str:
        if not isinstance(data, dict):
            raise ProviderResponseError("Unexpected response format from Gemini API.")
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            feedback = data.get("promptFeedback")
            if isinstance(feedback, dict) and feedback.get("blockReason"):
                raise ProviderResponseError(
                    f"Gemini blocked request: {feedback['blockReason']}."
                )
            raise ProviderResponseError("Gemini returned no candidate translations.")

        cand = candidates[0] if isinstance(candidates[0], dict) else {}
        content = cand.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list) or not parts:
            reason = cand.get("finishReason", "unknown")
            raise ProviderResponseError(
                f"Gemini returned empty content (finishReason={reason})."
            )
        non_thought_texts = [
            part.get("text", "")
            for part in parts
            if isinstance(part, dict)
            and part.get("thought") is not True
            and isinstance(part.get("text"), str)
        ]
        joined = "".join(non_thought_texts).strip()
        if not joined:
            all_texts = [
                part.get("text", "")
                for part in parts
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
            joined = "".join(all_texts).strip()
        if not joined:
            raise ProviderResponseError("Gemini returned empty text parts.")
        return joined

    def _call_gemini_batch(
        self,
        cues: list[CueInput],
        settings: TranslationSettings,
        api_key: str,
        cancel_event: Optional[threading.Event],
    ) -> dict[int, str]:
        cleaned_key = _validate_api_key(api_key)
        model = urllib.parse.quote(self._clean_model(settings), safe=".-_")
        url = f"{self._BASE_URL}/{model}:generateContent"
        system_prompt, user_prompt = _build_llm_prompts(cues, settings)

        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        }
        # API key MUST be passed via x-goog-api-key header, NEVER query string.
        headers = {"x-goog-api-key": cleaned_key}
        data = _http_json(
            url,
            method="POST",
            headers=headers,
            payload=payload,
            timeout=settings.timeout_seconds,
            cancel_event=cancel_event,
        )
        content = self._extract_content(data)
        expected_ids = {cue.index for cue in cues}
        return _parse_llm_translations(content, expected_ids)

    def translate_batch(
        self,
        cues: list[CueInput],
        settings: TranslationSettings,
        api_key: str = "",
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict[int, str]:
        if not cues:
            return {}
        cleaned_key = _validate_api_key(api_key)
        if not cleaned_key:
            raise AuthError("Gemini API key is required.")
        return _run_llm_with_missing_retries(
            cues,
            lambda subset: self._call_gemini_batch(subset, settings, cleaned_key, cancel_event),
            cancel_event,
        )

    def test_connection(
        self,
        settings: TranslationSettings,
        api_key: str = "",
    ) -> tuple[bool, str]:
        try:
            cleaned_key = _validate_api_key(api_key)
        except AuthError as exc:
            return False, str(exc)
        if not cleaned_key:
            return False, "Gemini API key is required."
        model_name = self._clean_model(settings)
        encoded = urllib.parse.quote(model_name, safe=".-_")
        url = f"{self._BASE_URL}/{encoded}"
        try:
            data = _http_json(
                url,
                method="GET",
                headers={"x-goog-api-key": cleaned_key},
                timeout=min(settings.timeout_seconds, 20),
                max_retries=0,
            )
            display = data.get("displayName") if isinstance(data, dict) else None
            return True, f"Connected to {display or model_name}."
        except TranslationError as exc:
            return False, str(exc)


class DeepLProvider(TranslationProvider):
    """DeepL REST API v2 provider with XML tag preservation, context, and formality."""

    id = "deepl"
    display_name = "DeepL"
    description = (
        "DeepL translation API (Free or Pro) with XML placeholder handling, "
        "context, and formality control."
    )
    supports_context = True
    supports_glossary = False
    supports_formality = True

    def requires_api_key(self, settings: TranslationSettings) -> bool:
        return True

    @staticmethod
    def _base_url(settings: TranslationSettings) -> str:
        return (
            "https://api-free.deepl.com"
            if settings.deepl_use_free_api
            else "https://api.deepl.com"
        )

    @staticmethod
    def _map_target_lang(code: str) -> str:
        cleaned = (code or "en").strip()
        lower = cleaned.lower().replace("_", "-")
        if lower in _DEEPL_TARGET_MAP:
            return _DEEPL_TARGET_MAP[lower]
        return lower.split("-", 1)[0].upper()

    @staticmethod
    def _map_source_lang(code: str) -> Optional[str]:
        cleaned = (code or "auto").strip()
        lower = cleaned.lower().replace("_", "-")
        if not lower or lower == "auto":
            return None
        if lower in _DEEPL_SOURCE_MAP:
            return _DEEPL_SOURCE_MAP[lower]
        return lower.split("-", 1)[0].upper()

    @staticmethod
    def _xml_escape_preserving_placeholders(text: str) -> str:
        if "&" not in text and "<" not in text and ">" not in text:
            return text
        parts = _XML_PLACEHOLDER_SPLIT_RE.split(text)
        out: list[str] = []
        for idx, part in enumerate(parts):
            if idx % 2 == 1:
                out.append(part)
            else:
                out.append(html.escape(part, quote=False))
        return "".join(out)

    @staticmethod
    def _xml_unescape_preserving_placeholders(text: str) -> str:
        if "&" not in text:
            return text
        parts = _XML_PLACEHOLDER_SPLIT_RE.split(text)
        out: list[str] = []
        for idx, part in enumerate(parts):
            if idx % 2 == 1:
                out.append(part)
            else:
                out.append(html.unescape(part))
        return "".join(out)

    @staticmethod
    def _build_context(cues: list[CueInput], settings: TranslationSettings) -> str:
        lines: list[str] = []
        if cues and cues[0].context_before:
            lines.extend(cues[0].context_before)
        if cues and cues[-1].context_after:
            lines.extend(cues[-1].context_after)
        if settings.custom_instructions.strip():
            lines.append(settings.custom_instructions.strip())
        return "\n".join(line for line in lines if line)

    @staticmethod
    def _extract_placeholder_tag_names(escaped_texts: list[str]) -> list[str]:
        tags: set[str] = set()
        for text in escaped_texts:
            if "<" in text:
                tags.update(_XML_PLACEHOLDER_TAG_NAME_RE.findall(text))
        return sorted(tags)

    def _build_payload(
        self,
        cues: list[CueInput],
        settings: TranslationSettings,
        *,
        include_formality: bool = True,
    ) -> dict[str, Any]:
        escaped_texts = [self._xml_escape_preserving_placeholders(c.text) for c in cues]
        payload: dict[str, Any] = {
            "text": escaped_texts,
            "target_lang": self._map_target_lang(settings.target_language),
            "tag_handling": "xml",
            "outline_detection": False,
        }
        non_splitting = self._extract_placeholder_tag_names(escaped_texts)
        if non_splitting:
            payload["non_splitting_tags"] = non_splitting
        src = self._map_source_lang(settings.source_language)
        if src:
            payload["source_lang"] = src
        if include_formality and settings.deepl_formality != "default":
            payload["formality"] = settings.deepl_formality
        ctx = self._build_context(cues, settings)
        if ctx:
            payload["context"] = ctx
        return payload

    @staticmethod
    def _payload_size_bytes(payload: dict[str, Any]) -> int:
        return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _pack_chunks(
        self,
        cues: list[CueInput],
        settings: TranslationSettings,
    ) -> list[list[CueInput]]:
        chunks: list[list[CueInput]] = []
        current: list[CueInput] = []

        for cue in cues:
            if not current:
                current = [cue]
                continue
            if len(current) >= _DEEPL_MAX_TEXTS:
                chunks.append(current)
                current = [cue]
                continue
            candidate = current + [cue]
            if (
                self._payload_size_bytes(self._build_payload(candidate, settings))
                > _DEEPL_MAX_BODY_BYTES
            ):
                chunks.append(current)
                current = [cue]
            else:
                current = candidate

        if current:
            chunks.append(current)
        return chunks

    def translate_batch(
        self,
        cues: list[CueInput],
        settings: TranslationSettings,
        api_key: str = "",
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict[int, str]:
        if not cues:
            return {}
        cleaned_key = _validate_api_key(api_key)
        if not cleaned_key:
            raise AuthError("DeepL API key is required.")

        url = f"{self._base_url(settings)}/v2/translate"
        headers = {"Authorization": f"DeepL-Auth-Key {cleaned_key}"}

        results: dict[int, str] = {}
        include_formality = True

        for chunk in self._pack_chunks(cues, settings):
            _check_cancelled(cancel_event)
            payload = self._build_payload(
                chunk,
                settings,
                include_formality=include_formality,
            )

            try:
                data = _http_json(
                    url,
                    method="POST",
                    headers=headers,
                    payload=payload,
                    timeout=settings.timeout_seconds,
                    cancel_event=cancel_event,
                )
            except ProviderResponseError as exc:
                if "formality" in payload and "formality" in str(exc).lower():
                    include_formality = False
                    retry_payload = dict(payload)
                    retry_payload.pop("formality", None)
                    data = _http_json(
                        url,
                        method="POST",
                        headers=headers,
                        payload=retry_payload,
                        timeout=settings.timeout_seconds,
                        cancel_event=cancel_event,
                    )
                else:
                    raise

            translations = data.get("translations") if isinstance(data, dict) else None
            if not isinstance(translations, list) or len(translations) != len(chunk):
                raise ProviderResponseError(
                    "DeepL returned an unexpected number of translations."
                )

            for cue, item in zip(chunk, translations):
                if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                    raise ProviderResponseError("DeepL returned a malformed translation entry.")
                results[cue.index] = self._xml_unescape_preserving_placeholders(item["text"])
        return results

    def test_connection(
        self,
        settings: TranslationSettings,
        api_key: str = "",
    ) -> tuple[bool, str]:
        try:
            cleaned_key = _validate_api_key(api_key)
        except AuthError as exc:
            return False, str(exc)
        if not cleaned_key:
            return False, "DeepL API key is required."
        url = f"{self._base_url(settings)}/v2/usage"
        try:
            data = _http_json(
                url,
                method="GET",
                headers={"Authorization": f"DeepL-Auth-Key {cleaned_key}"},
                timeout=min(settings.timeout_seconds, 20),
                max_retries=0,
            )
            if isinstance(data, dict) and "character_count" in data and "character_limit" in data:
                used = int(data["character_count"])
                limit = int(data["character_limit"])
                return True, f"Connected to DeepL ({used:,} / {limit:,} chars used)."
            return True, "Connected to DeepL."
        except TranslationError as exc:
            return False, str(exc)


class LibreTranslateProvider(TranslationProvider):
    """Self-hosted or hosted LibreTranslate API provider."""

    id = "libretranslate"
    display_name = "LibreTranslate"
    description = "Self-hosted or hosted open-source LibreTranslate server."
    supports_context = False
    supports_glossary = False
    supports_formality = False

    def requires_api_key(self, settings: TranslationSettings) -> bool:
        return False

    @staticmethod
    def _map_lang(code: str) -> str:
        lower = (code or "auto").strip().lower().replace("_", "-")
        if lower in _LIBRETRANSLATE_LANG_MAP:
            return _LIBRETRANSLATE_LANG_MAP[lower]
        return lower.split("-", 1)[0]

    def _translate_single(
        self,
        url: str,
        text: str,
        src: str,
        tgt: str,
        api_key: str,
        timeout: int,
        cancel_event: Optional[threading.Event],
    ) -> str:
        payload: dict[str, Any] = {
            "q": text,
            "source": src,
            "target": tgt,
            "format": "text",
        }
        if api_key.strip():
            payload["api_key"] = api_key.strip()
        data = _http_json(
            url,
            method="POST",
            payload=payload,
            timeout=timeout,
            cancel_event=cancel_event,
        )
        translated = data.get("translatedText") if isinstance(data, dict) else None
        if isinstance(translated, list) and len(translated) == 1 and isinstance(translated[0], str):
            return translated[0]
        if not isinstance(translated, str):
            raise ProviderResponseError("LibreTranslate returned an invalid translation.")
        return translated

    def translate_batch(
        self,
        cues: list[CueInput],
        settings: TranslationSettings,
        api_key: str = "",
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict[int, str]:
        if not cues:
            return {}
        base_url = _validate_http_url(settings.libretranslate_url, "LibreTranslate URL")
        endpoint = f"{base_url}/translate"
        src = self._map_lang(settings.source_language)
        tgt = self._map_lang(settings.target_language)

        if len(cues) == 1:
            translated = self._translate_single(
                endpoint,
                cues[0].text,
                src,
                tgt,
                api_key,
                settings.timeout_seconds,
                cancel_event,
            )
            return {cues[0].index: translated}

        payload: dict[str, Any] = {
            "q": [cue.text for cue in cues],
            "source": src,
            "target": tgt,
            "format": "text",
        }
        if api_key.strip():
            payload["api_key"] = api_key.strip()

        try:
            data = _http_json(
                endpoint,
                method="POST",
                payload=payload,
                timeout=settings.timeout_seconds,
                cancel_event=cancel_event,
            )
            translated_list = data.get("translatedText") if isinstance(data, dict) else None
            if (
                isinstance(translated_list, list)
                and len(translated_list) == len(cues)
                and all(isinstance(item, str) for item in translated_list)
            ):
                return {cue.index: text for cue, text in zip(cues, translated_list)}
        except (AuthError, RateLimitError, NetworkError, TranslationCancelledError):
            raise
        except ProviderResponseError:
            # Older LibreTranslate instances reject array `q`; fall back per cue.
            pass

        results: dict[int, str] = {}
        for cue in cues:
            _check_cancelled(cancel_event)
            results[cue.index] = self._translate_single(
                endpoint,
                cue.text,
                src,
                tgt,
                api_key,
                settings.timeout_seconds,
                cancel_event,
            )
        return results

    def test_connection(
        self,
        settings: TranslationSettings,
        api_key: str = "",
    ) -> tuple[bool, str]:
        try:
            base_url = _validate_http_url(settings.libretranslate_url, "LibreTranslate URL")
        except TranslationError as exc:
            return False, str(exc)
        timeout = min(settings.timeout_seconds, 20)
        try:
            data = _http_json(
                f"{base_url}/languages",
                method="GET",
                timeout=timeout,
                max_retries=0,
            )
            if not isinstance(data, list):
                return (
                    False,
                    "Unexpected response from LibreTranslate /languages endpoint.",
                )

            cleaned_key = (api_key or "").strip()
            if cleaned_key:
                src = self._map_lang(settings.source_language)
                tgt = self._map_lang(settings.target_language)
                codes = [
                    item["code"]
                    for item in data
                    if isinstance(item, dict) and isinstance(item.get("code"), str)
                ]
                if codes and tgt not in codes:
                    tgt = codes[0]
                if src != "auto" and (src == tgt or (codes and src not in codes)):
                    src = "auto"

                check_data = _http_json(
                    f"{base_url}/translate",
                    method="POST",
                    payload={
                        "q": "Hello",
                        "source": src,
                        "target": tgt,
                        "format": "text",
                        "api_key": cleaned_key,
                    },
                    timeout=timeout,
                    max_retries=0,
                )
                translated = (
                    check_data.get("translatedText")
                    if isinstance(check_data, dict)
                    else None
                )
                if not isinstance(translated, str):
                    return (
                        False,
                        "LibreTranslate /translate check returned an invalid response.",
                    )

            return True, f"Connected to LibreTranslate ({len(data)} languages)."
        except TranslationError as exc:
            return False, str(exc)


class GoogleFreeProvider(TranslationProvider):
    """Zero-config Google Translate web endpoint with chunking and per-cue fallback."""

    id = "google_free"
    display_name = "Google Translate (Free)"
    description = "No API key required. Uses the public Google Translate web endpoint."
    supports_context = False
    supports_glossary = False
    supports_formality = False

    def requires_api_key(self, settings: TranslationSettings) -> bool:
        return False

    @staticmethod
    def _map_lang(code: str) -> str:
        cleaned = (code or "auto").strip()
        lower = cleaned.lower().replace("_", "-")
        if lower in _GOOGLE_LANG_MAP:
            return _GOOGLE_LANG_MAP[lower]
        return cleaned

    def _translate_raw(
        self,
        text: str,
        sl: str,
        tl: str,
        timeout: int,
        cancel_event: Optional[threading.Event],
    ) -> str:
        query = urllib.parse.urlencode(
            {
                "client": "gtx",
                "sl": sl,
                "tl": tl,
                "dt": "t",
                "q": text,
            }
        )
        url = f"{_GOOGLE_FREE_ENDPOINT}?{query}"
        data = _http_json(
            url,
            method="GET",
            timeout=timeout,
            cancel_event=cancel_event,
        )
        if not isinstance(data, list) or not data or not isinstance(data[0], list):
            raise ProviderResponseError("Unexpected response from Google Translate.")
        segments = [
            seg[0]
            for seg in data[0]
            if isinstance(seg, list) and seg and isinstance(seg[0], str)
        ]
        if text and not segments:
            raise ProviderResponseError("Google Translate returned an empty response.")
        return "".join(segments)

    @staticmethod
    def _choose_marker_base(cues: list[CueInput]) -> int:
        combined = "\n".join(cue.text for cue in cues)
        count = max(1, len(cues))
        base = _GOOGLE_MARKER_BASE
        while any(str(base + i) in combined for i in range(count)):
            base += 10000
        return base

    @staticmethod
    def _pack_chunks(cues: list[CueInput], budget: int = _GOOGLE_URL_BUDGET) -> list[list[CueInput]]:
        chunks: list[list[CueInput]] = []
        current: list[CueInput] = []
        current_len = 0
        sep_overhead = len(urllib.parse.quote("\n[7391000]\n", safe=""))

        for cue in cues:
            encoded_len = len(urllib.parse.quote(cue.text, safe=""))
            added = encoded_len + (sep_overhead if current else 0)
            if current and current_len + added > budget:
                chunks.append(current)
                current = [cue]
                current_len = encoded_len
            else:
                current.append(cue)
                current_len += added
        if current:
            chunks.append(current)
        return chunks

    @staticmethod
    def _split_by_markers(translated: str, markers: list[int]) -> Optional[list[str]]:
        """Split ``translated`` on ordered numeric markers, returning None on mismatch."""
        parts: list[str] = []
        pos = 0
        for marker in markers:
            pattern = re.compile(rf"[\[\(【]\s*{marker}\s*[\]\)】]")
            matches = list(pattern.finditer(translated, pos))
            if not matches:
                return None
            # Reject duplicate marker occurrences later in the text.
            if len(matches) > 1:
                return None
            match = matches[0]
            seg = translated[pos : match.start()]
            parts.append(seg)
            pos = match.end()
        parts.append(translated[pos:])

        if len(parts) != len(markers) + 1:
            return None

        cleaned: list[str] = []
        last_idx = len(parts) - 1
        for i, seg in enumerate(parts):
            # Strip only the boundary newlines/spaces injected around separators.
            if i > 0:
                seg = seg.lstrip(" \t")
                if seg.startswith("\r\n"):
                    seg = seg[2:]
                elif seg.startswith("\n"):
                    seg = seg[1:]
                seg = seg.lstrip(" \t")
            if i < last_idx:
                seg = seg.rstrip(" \t")
                if seg.endswith("\r\n"):
                    seg = seg[:-2]
                elif seg.endswith("\n"):
                    seg = seg[:-1]
                seg = seg.rstrip(" \t")
            cleaned.append(seg)
        return cleaned

    def translate_batch(
        self,
        cues: list[CueInput],
        settings: TranslationSettings,
        api_key: str = "",
        *,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict[int, str]:
        if not cues:
            return {}
        sl = self._map_lang(settings.source_language)
        tl = self._map_lang(settings.target_language)
        results: dict[int, str] = {}

        for chunk in self._pack_chunks(cues):
            _check_cancelled(cancel_event)
            if len(chunk) == 1:
                cue = chunk[0]
                results[cue.index] = self._translate_raw(
                    cue.text, sl, tl, settings.timeout_seconds, cancel_event
                )
                continue

            base = self._choose_marker_base(chunk)
            markers = [base + i for i in range(len(chunk) - 1)]
            joined_parts: list[str] = []
            for idx, cue in enumerate(chunk):
                if idx > 0:
                    joined_parts.append(f"\n[{markers[idx - 1]}]\n")
                joined_parts.append(cue.text)
            joined = "".join(joined_parts)

            translated_block = self._translate_raw(
                joined, sl, tl, settings.timeout_seconds, cancel_event
            )
            split_texts = self._split_by_markers(translated_block, markers)
            if split_texts is not None:
                for cue, text in zip(chunk, split_texts):
                    results[cue.index] = text
                continue

            # Marker mismatch: fall back cleanly to translating each cue individually.
            logger.debug("Google Free marker mismatch; falling back to per-cue requests")
            for cue in chunk:
                _check_cancelled(cancel_event)
                results[cue.index] = self._translate_raw(
                    cue.text, sl, tl, settings.timeout_seconds, cancel_event
                )

        return results

    def test_connection(
        self,
        settings: TranslationSettings,
        api_key: str = "",
    ) -> tuple[bool, str]:
        tl = self._map_lang(settings.target_language or "en")
        try:
            translated = self._translate_raw(
                "Hello",
                "en",
                tl,
                min(settings.timeout_seconds, 20),
                cancel_event=None,
            )
            if not translated.strip():
                return False, "Google Translate returned an empty response."
            return True, f'Connected ("Hello" -> "{translated.strip()}").'
        except TranslationError as exc:
            return False, str(exc)


PROVIDERS: dict[str, TranslationProvider] = {
    "google_free": GoogleFreeProvider(),
    "openai_compat": OpenAICompatProvider(),
    "gemini": GeminiProvider(),
    "deepl": DeepLProvider(),
    "libretranslate": LibreTranslateProvider(),
}

__all__ = [
    "PROVIDER_ORDER",
    "PROVIDERS",
    "SafeRedirectHandler",
    "TranslationProvider",
    "OpenAICompatProvider",
    "GeminiProvider",
    "DeepLProvider",
    "LibreTranslateProvider",
    "GoogleFreeProvider",
    "get_provider",
]


def get_provider(provider_id: str) -> TranslationProvider:
    """Look up a built-in translation provider by its ID."""
    provider = PROVIDERS.get(provider_id)
    if provider is None:
        raise ValueError(f"Unknown translation provider: {provider_id!r}")
    return provider
