"""Pure-Python data models, presets, language tables, and exceptions for translation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from typing import Any, Optional

PROVIDER_ORDER: tuple[str, ...] = (
    "google_free",
    "openai_compat",
    "gemini",
    "deepl",
    "libretranslate",
)


@dataclass(frozen=True)
class OpenAICompatPreset:
    """Configuration preset for an OpenAI-compatible chat completions endpoint."""

    id: str
    display_name: str
    base_url: str
    default_model: str
    requires_key: bool = True


OPENAI_COMPAT_PRESETS: dict[str, OpenAICompatPreset] = {
    "openai": OpenAICompatPreset(
        id="openai",
        display_name="OpenAI",
        base_url="https://api.openai.com/v1",
        default_model="gpt-4o-mini",
        requires_key=True,
    ),
    "ollama": OpenAICompatPreset(
        id="ollama",
        display_name="Ollama (Local)",
        base_url="http://localhost:11434/v1",
        default_model="llama3.2",
        requires_key=False,
    ),
    "lmstudio": OpenAICompatPreset(
        id="lmstudio",
        display_name="LM Studio (Local)",
        base_url="http://localhost:1234/v1",
        default_model="local-model",
        requires_key=False,
    ),
    "openrouter": OpenAICompatPreset(
        id="openrouter",
        display_name="OpenRouter",
        base_url="https://openrouter.ai/api/v1",
        default_model="openai/gpt-4o-mini",
        requires_key=True,
    ),
    "deepseek": OpenAICompatPreset(
        id="deepseek",
        display_name="DeepSeek",
        base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
        requires_key=True,
    ),
    "custom": OpenAICompatPreset(
        id="custom",
        display_name="Custom Endpoint",
        base_url="",
        default_model="",
        requires_key=False,
    ),
}

OPENAI_COMPAT_PRESET_ORDER: tuple[str, ...] = tuple(OPENAI_COMPAT_PRESETS.keys())

LANGUAGES: tuple[tuple[str, str], ...] = (
    ("en", "English"),
    ("ar", "Arabic"),
    ("zh-Hans", "Chinese (Simplified)"),
    ("zh-Hant", "Chinese (Traditional)"),
    ("fr", "French"),
    ("de", "German"),
    ("es", "Spanish"),
    ("it", "Italian"),
    ("ja", "Japanese"),
    ("ko", "Korean"),
    ("pt", "Portuguese"),
    ("pt-BR", "Portuguese (Brazil)"),
    ("ru", "Russian"),
    ("tr", "Turkish"),
    ("fa", "Persian"),
    ("he", "Hebrew"),
    ("ur", "Urdu"),
    ("hi", "Hindi"),
    ("id", "Indonesian"),
    ("nl", "Dutch"),
    ("pl", "Polish"),
    ("sv", "Swedish"),
    ("uk", "Ukrainian"),
    ("vi", "Vietnamese"),
    ("th", "Thai"),
    ("el", "Greek"),
    ("cs", "Czech"),
    ("ro", "Romanian"),
    ("hu", "Hungarian"),
    ("da", "Danish"),
    ("fi", "Finnish"),
    ("no", "Norwegian"),
    ("ms", "Malay"),
    ("bn", "Bengali"),
    ("ta", "Tamil"),
    ("bg", "Bulgarian"),
    ("hr", "Croatian"),
    ("sr", "Serbian"),
    ("sk", "Slovak"),
    ("sl", "Slovenian"),
    ("ca", "Catalan"),
    ("tl", "Tagalog / Filipino"),
)

SOURCE_LANGUAGES: tuple[tuple[str, str], ...] = (("auto", "Auto-detect"),) + LANGUAGES

LANGUAGE_NAMES: dict[str, str] = {code: name for code, name in SOURCE_LANGUAGES}

RTL_LANGUAGE_CODES: frozenset[str] = frozenset(
    {"ar", "he", "iw", "fa", "ur", "ps", "sd", "yi", "ku", "ckb", "dv", "ug"}
)

VALID_DEEPL_FORMALITIES: tuple[str, ...] = (
    "default",
    "more",
    "less",
    "prefer_more",
    "prefer_less",
)


def is_rtl_language(code: str) -> bool:
    """Return True if ``code`` identifies a right-to-left language."""
    if not isinstance(code, str):
        return False
    cleaned = code.strip().lower().replace("_", "-")
    if not cleaned:
        return False
    if cleaned in RTL_LANGUAGE_CODES:
        return True
    primary = cleaned.split("-", 1)[0]
    return primary in RTL_LANGUAGE_CODES


def get_language_name(code: str) -> str:
    """Return a display name for a language code, falling back to the code itself."""
    if not isinstance(code, str):
        return ""
    cleaned = code.strip()
    if cleaned in LANGUAGE_NAMES:
        return LANGUAGE_NAMES[cleaned]
    lower = cleaned.lower()
    for lang_code, name in SOURCE_LANGUAGES:
        if lang_code.lower() == lower:
            return name
    return cleaned


def _coerce_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return default


def _coerce_int(val: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(val, bool):
        return default
    try:
        parsed = int(round(float(val)))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, parsed))


@dataclass
class TranslationSettings:
    """Persistent user preferences for subtitle translation (never stores API keys)."""

    provider: str = "google_free"
    source_language: str = "auto"
    target_language: str = "en"
    openai_preset: str = "openai"
    openai_base_url: str = None  # type: ignore[assignment]
    openai_model: str = None  # type: ignore[assignment]
    gemini_model: str = "gemini-2.5-flash"
    deepl_use_free_api: bool = True
    deepl_formality: str = "default"
    libretranslate_url: str = "http://localhost:5000"
    batch_size: int = 20
    timeout_seconds: int = 60
    skip_comments: bool = True
    apply_rtl_polish: bool = True
    custom_instructions: str = ""
    glossary: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.provider, str):
            prov = self.provider.strip().lower()
            self.provider = prov if prov in PROVIDER_ORDER else "google_free"
        else:
            self.provider = "google_free"

        if isinstance(self.source_language, str):
            src = self.source_language.strip()
            if not src or src.lower() == "auto" or any(ch.isspace() for ch in src):
                self.source_language = "auto"
            else:
                self.source_language = src
        else:
            self.source_language = "auto"

        if isinstance(self.target_language, str):
            tgt = self.target_language.strip()
            if not tgt or tgt.lower() == "auto" or any(ch.isspace() for ch in tgt):
                self.target_language = "en"
            else:
                self.target_language = tgt
        else:
            self.target_language = "en"

        if isinstance(self.openai_preset, str):
            preset = self.openai_preset.strip().lower()
            self.openai_preset = preset if preset in OPENAI_COMPAT_PRESETS else "openai"
        else:
            self.openai_preset = "openai"

        preset_info = OPENAI_COMPAT_PRESETS[self.openai_preset]
        if isinstance(self.openai_base_url, str):
            url = self.openai_base_url.strip().rstrip("/")
            self.openai_base_url = url
        else:
            self.openai_base_url = preset_info.base_url

        if isinstance(self.openai_model, str):
            self.openai_model = self.openai_model.strip()
        else:
            self.openai_model = preset_info.default_model

        if isinstance(self.gemini_model, str):
            model = self.gemini_model.strip()
            self.gemini_model = model if model else "gemini-2.5-flash"
        else:
            self.gemini_model = "gemini-2.5-flash"

        self.deepl_use_free_api = _coerce_bool(self.deepl_use_free_api, True)

        if isinstance(self.deepl_formality, str):
            formality = self.deepl_formality.strip().lower()
            self.deepl_formality = (
                formality if formality in VALID_DEEPL_FORMALITIES else "default"
            )
        else:
            self.deepl_formality = "default"

        if isinstance(self.libretranslate_url, str):
            lt_url = self.libretranslate_url.strip().rstrip("/")
            self.libretranslate_url = lt_url if lt_url else "http://localhost:5000"
        else:
            self.libretranslate_url = "http://localhost:5000"

        self.batch_size = _coerce_int(self.batch_size, 20, 1, 100)
        self.timeout_seconds = _coerce_int(self.timeout_seconds, 60, 5, 300)
        self.skip_comments = _coerce_bool(self.skip_comments, True)
        self.apply_rtl_polish = _coerce_bool(self.apply_rtl_polish, True)

        if not isinstance(self.custom_instructions, str):
            self.custom_instructions = ""
        if not isinstance(self.glossary, str):
            self.glossary = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, values: Optional[dict[str, Any]]) -> "TranslationSettings":
        """Load user settings; damaged or obsolete fields fall back safely."""
        if not isinstance(values, dict):
            return cls()
        names = {f.name for f in fields(cls)}
        try:
            return cls(**{k: v for k, v in values.items() if k in names})
        except (TypeError, ValueError):
            return cls()


class CueStatus(Enum):
    """Per-cue translation review status tracked by :class:`TranslationSession`."""

    UNTRANSLATED = "untranslated"
    TRANSLATED = "translated"
    EDITED = "edited"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class CueInput:
    """Protected subtitle cue passed to a translation provider."""

    index: int
    text: str
    actor: str = ""
    style: str = ""
    context_before: tuple[str, ...] = ()
    context_after: tuple[str, ...] = ()


@dataclass(frozen=True)
class TranslationProgress:
    """Progress snapshot emitted while translating a document."""

    completed: int
    total: int
    failed: int
    skipped: int
    current_batch: int
    total_batches: int
    message: str = ""


@dataclass
class TranslationRunResult:
    """Outcome of translating a document or selection of cues."""

    translations: dict[int, str] = field(default_factory=dict)
    errors: dict[int, str] = field(default_factory=dict)
    skipped: dict[int, str] = field(default_factory=dict)
    cancelled: bool = False
    rtl_style_names: list[str] = field(default_factory=list)


class TranslationError(Exception):
    """Base exception for subtitle translation errors."""


class AuthError(TranslationError):
    """Authentication or authorization failure (HTTP 401/403 or missing API key)."""


class RateLimitError(TranslationError):
    """Provider rate-limit or quota exhaustion (HTTP 429)."""

    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


class NetworkError(TranslationError):
    """Network connectivity, DNS, TLS, timeout, or transient gateway failure."""


class ProviderResponseError(TranslationError):
    """Malformed, unexpected, or rejected response from a translation provider."""


class TranslationCancelledError(TranslationError):
    """Translation job was cancelled by the caller."""
