"""Stdlib-only translation providers (OpenAI-compatible, Gemini, DeepL, LibreTranslate, Google)."""

from __future__ import annotations

from abc import ABC, abstractmethod
import html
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
_XML_PLACEHOLDER_SPLIT_RE = re.compile(r"(<t\d+/>)")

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
    cleaned = (url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ProviderResponseError(f"Invalid {label}: expected an http(s) URL.")
    return cleaned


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
    req_headers = {"User-Agent": _USER_AGENT}
    if headers:
        req_headers.update(headers)

    attempts = max(1, max_retries + 1)
    for attempt in range(attempts):
        _check_cancelled(cancel_event)
        req = urllib.request.Request(
            url,
            data=body,
            headers=req_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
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
        except OSError as exc:
            raise NetworkError(f"Network error: {exc}") from exc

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


def _extract_json_value(raw_text: str) -> Any:
    """Parse JSON from an LLM response, tolerating markdown fences and stray prose."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        raise ProviderResponseError("Model returned an empty response.")

    fence = _CODE_FENCE_RE.search(cleaned)
    if fence:
        cleaned = fence.group(1).strip()

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # Fallback: locate the first balanced JSON object or array in the response.
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch in "{[":
            try:
                obj, _end = decoder.raw_decode(cleaned, idx)
                return obj
            except json.JSONDecodeError:
                continue

    raise ProviderResponseError("Model returned malformed JSON that could not be parsed.")


def _parse_llm_translations(raw_text: str, expected_ids: set[int]) -> dict[int, str]:
    """Extract ``{cue_id: translated_text}`` from a structured LLM JSON response."""
    data = _extract_json_value(raw_text)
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
            if raw_id is None or not isinstance(text, str):
                continue
            try:
                cue_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if cue_id in expected_ids:
                results[cue_id] = text
    elif isinstance(entries, dict):
        for raw_id, text in entries.items():
            if not isinstance(text, str):
                continue
            try:
                cue_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if cue_id in expected_ids:
                results[cue_id] = text
    else:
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
        cleaned_key = (api_key or "").strip()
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

        try:
            data = _http_json(
                endpoint,
                method="POST",
                headers=headers,
                payload=payload,
                timeout=settings.timeout_seconds,
                cancel_event=cancel_event,
            )
        except ProviderResponseError as exc:
            # Some local/custom OpenAI-compatible servers reject response_format.
            if "HTTP 400" in str(exc) or "HTTP 422" in str(exc):
                fallback_payload = dict(payload)
                fallback_payload.pop("response_format", None)
                data = _http_json(
                    endpoint,
                    method="POST",
                    headers=headers,
                    payload=fallback_payload,
                    timeout=settings.timeout_seconds,
                    cancel_event=cancel_event,
                )
            else:
                raise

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
        if self.requires_api_key(settings) and not (api_key or "").strip():
            raise AuthError("API key is required for the selected OpenAI-compatible preset.")
        return _run_llm_with_missing_retries(
            cues,
            lambda subset: self._call_chat_batch(subset, settings, api_key, cancel_event),
            cancel_event,
        )

    def test_connection(
        self,
        settings: TranslationSettings,
        api_key: str = "",
    ) -> tuple[bool, str]:
        if self.requires_api_key(settings) and not (api_key or "").strip():
            return False, "API key is required for this preset."
        try:
            base_url = self._resolve_base_url(settings)
            model = self._resolve_model(settings)
        except TranslationError as exc:
            return False, str(exc)

        headers = self._headers(base_url, api_key)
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
            data = _http_json(
                f"{base_url}/chat/completions",
                method="POST",
                headers=headers,
                payload={
                    "model": model,
                    "messages": [{"role": "user", "content": "Reply with OK"}],
                    "max_tokens": 5,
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
        texts = [
            part.get("text", "")
            for part in parts
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        joined = "".join(texts).strip()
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
        headers = {"x-goog-api-key": api_key.strip()}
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
        if not (api_key or "").strip():
            raise AuthError("Gemini API key is required.")
        return _run_llm_with_missing_retries(
            cues,
            lambda subset: self._call_gemini_batch(subset, settings, api_key, cancel_event),
            cancel_event,
        )

    def test_connection(
        self,
        settings: TranslationSettings,
        api_key: str = "",
    ) -> tuple[bool, str]:
        cleaned_key = (api_key or "").strip()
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
        cleaned_key = (api_key or "").strip()
        if not cleaned_key:
            raise AuthError("DeepL API key is required.")

        url = f"{self._base_url(settings)}/v2/translate"
        headers = {"Authorization": f"DeepL-Auth-Key {cleaned_key}"}

        payload: dict[str, Any] = {
            "text": [self._xml_escape_preserving_placeholders(c.text) for c in cues],
            "target_lang": self._map_target_lang(settings.target_language),
            "tag_handling": "xml",
        }
        src = self._map_source_lang(settings.source_language)
        if src:
            payload["source_lang"] = src
        if settings.deepl_formality != "default":
            payload["formality"] = settings.deepl_formality
        ctx = self._build_context(cues, settings)
        if ctx:
            payload["context"] = ctx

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
        if not isinstance(translations, list) or len(translations) != len(cues):
            raise ProviderResponseError(
                "DeepL returned an unexpected number of translations."
            )

        results: dict[int, str] = {}
        for cue, item in zip(cues, translations):
            if not isinstance(item, dict) or not isinstance(item.get("text"), str):
                raise ProviderResponseError("DeepL returned a malformed translation entry.")
            results[cue.index] = self._xml_unescape_preserving_placeholders(item["text"])
        return results

    def test_connection(
        self,
        settings: TranslationSettings,
        api_key: str = "",
    ) -> tuple[bool, str]:
        cleaned_key = (api_key or "").strip()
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
        try:
            data = _http_json(
                f"{base_url}/languages",
                method="GET",
                timeout=min(settings.timeout_seconds, 20),
                max_retries=0,
            )
            if isinstance(data, list):
                return True, f"Connected to LibreTranslate ({len(data)} languages)."
            return True, "Connected to LibreTranslate."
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
        return "".join(segments)

    @staticmethod
    def _choose_marker_base(cues: list[CueInput]) -> int:
        combined = "\n".join(cue.text for cue in cues)
        base = _GOOGLE_MARKER_BASE
        while str(base) in combined:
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
            if i < last_idx:
                seg = seg.rstrip(" \t")
                if seg.endswith("\r\n"):
                    seg = seg[:-2]
                elif seg.endswith("\n"):
                    seg = seg[:-1]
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
