"""Pure-Python subtitle translation engine for Gsub."""

from gsub.translation.markup import (
    ProtectedText,
    is_translatable_cue,
    post_process_rtl,
    protect_markup,
    restore_markup,
)
from gsub.translation.models import (
    AuthError,
    CueInput,
    CueStatus,
    LANGUAGES,
    LANGUAGE_NAMES,
    NetworkError,
    OPENAI_COMPAT_PRESET_ORDER,
    OPENAI_COMPAT_PRESETS,
    OpenAICompatPreset,
    PROVIDER_ORDER,
    ProviderResponseError,
    RTL_LANGUAGE_CODES,
    RateLimitError,
    SOURCE_LANGUAGES,
    TranslationCancelledError,
    TranslationError,
    TranslationProgress,
    TranslationRunResult,
    TranslationSettings,
    VALID_DEEPL_FORMALITIES,
    get_language_name,
    is_rtl_language,
)
from gsub.translation.providers import (
    DeepLProvider,
    GeminiProvider,
    GoogleFreeProvider,
    LibreTranslateProvider,
    OpenAICompatProvider,
    PROVIDERS,
    TranslationProvider,
    get_provider,
)
from gsub.translation.secrets import PROVIDER_ENV_VARS, SecretStore
from gsub.translation.service import (
    TranslationService,
    TranslationSession,
    suggest_translated_filename,
)

__all__ = [
    # models
    "PROVIDER_ORDER",
    "OPENAI_COMPAT_PRESETS",
    "OPENAI_COMPAT_PRESET_ORDER",
    "OpenAICompatPreset",
    "LANGUAGES",
    "SOURCE_LANGUAGES",
    "LANGUAGE_NAMES",
    "RTL_LANGUAGE_CODES",
    "VALID_DEEPL_FORMALITIES",
    "is_rtl_language",
    "get_language_name",
    "TranslationSettings",
    "CueStatus",
    "CueInput",
    "TranslationProgress",
    "TranslationRunResult",
    "TranslationError",
    "AuthError",
    "RateLimitError",
    "NetworkError",
    "ProviderResponseError",
    "TranslationCancelledError",
    # markup
    "ProtectedText",
    "is_translatable_cue",
    "protect_markup",
    "restore_markup",
    "post_process_rtl",
    # secrets
    "PROVIDER_ENV_VARS",
    "SecretStore",
    # providers
    "TranslationProvider",
    "OpenAICompatProvider",
    "GeminiProvider",
    "DeepLProvider",
    "LibreTranslateProvider",
    "GoogleFreeProvider",
    "PROVIDERS",
    "get_provider",
    # service
    "TranslationSession",
    "TranslationService",
    "suggest_translated_filename",
]
