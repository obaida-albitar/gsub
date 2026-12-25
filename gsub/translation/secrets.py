"""API key storage for translation providers.

Lookup order:
1. Environment variable (``OPENAI_API_KEY``, ``GEMINI_API_KEY``,
   ``DEEPL_API_KEY``, ``LIBRETRANSLATE_API_KEY``)
2. OS keyring via optional ``gi.repository.Secret`` (libsecret)
3. Atomic ``0o600`` fallback ``secrets.json`` inside Gsub's config directory

API keys are never logged and never written to ``config.json``.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from typing import Any, Optional

logger = logging.getLogger(__name__)

PROVIDER_ENV_VARS: dict[str, str] = {
    "openai_compat": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "deepl": "DEEPL_API_KEY",
    "libretranslate": "LIBRETRANSLATE_API_KEY",
}

_SECRET_SCHEMA_NAME = "io.github.obaidaalbitar.gsub.TranslationApiKey"
_SECRETS_FILENAME = "secrets.json"


def _import_secret_module() -> Any:
    """Import ``gi.repository.Secret`` lazily, returning None if unavailable."""
    try:
        import gi

        gi.require_version("Secret", "1")
        from gi.repository import Secret

        return Secret
    except Exception:
        return None


def _get_config_dir(config_dir: Optional[str] = None) -> str:
    # Lazy import avoids circular dependency with gsub.preferences.
    from gsub.preferences import get_config_dir

    return get_config_dir(config_dir)


class SecretStore:
    """Manage translation provider API keys via env, libsecret, or 0600 file fallback."""

    def __init__(
        self,
        config_dir: Optional[str] = None,
        *,
        enable_keyring: bool = True,
    ) -> None:
        self._config_dir = config_dir
        self._enable_keyring = bool(enable_keyring)
        self._secret_mod: Any = None
        self._schema: Any = None

        if self._enable_keyring:
            mod = _import_secret_module()
            if mod is not None:
                try:
                    schema = mod.Schema.new(
                        _SECRET_SCHEMA_NAME,
                        mod.SchemaFlags.NONE,
                        {"provider": mod.SchemaAttributeType.STRING},
                    )
                    self._secret_mod = mod
                    self._schema = schema
                except Exception:
                    logger.debug("libsecret schema initialization failed; using file fallback")
                    self._secret_mod = None
                    self._schema = None

    @staticmethod
    def env_var_name(provider_id: str) -> Optional[str]:
        """Return the environment variable name for ``provider_id``, if any."""
        return PROVIDER_ENV_VARS.get(provider_id)

    def has_keyring(self) -> bool:
        """Return True if the libsecret keyring backend is available."""
        return self._secret_mod is not None and self._schema is not None

    def _secrets_file_path(self) -> str:
        return os.path.join(_get_config_dir(self._config_dir), _SECRETS_FILENAME)

    def _read_file_secrets(self) -> dict[str, str]:
        path = self._secrets_file_path()
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {}
            return {
                str(k): str(v).strip()
                for k, v in data.items()
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }
        except (OSError, json.JSONDecodeError):
            logger.debug("Failed reading fallback secrets file")
            return {}

    def _write_file_secrets(self, secrets: dict[str, str]) -> None:
        path = self._secrets_file_path()
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        payload = json.dumps(secrets, indent=2, sort_keys=True)
        tmp_path: Optional[str] = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{_SECRETS_FILENAME}.",
                suffix=".tmp",
                dir=parent,
            )
            try:
                # Ensure 0o600 permissions BEFORE writing any key material.
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    fd = -1
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
            finally:
                if fd != -1:
                    os.close(fd)
            os.replace(tmp_path, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except Exception:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
            raise

    def _delete_from_file(self, provider_id: str) -> None:
        secrets = self._read_file_secrets()
        if provider_id not in secrets:
            return
        secrets.pop(provider_id, None)
        if secrets:
            self._write_file_secrets(secrets)
        else:
            path = self._secrets_file_path()
            try:
                if os.path.exists(path):
                    os.unlink(path)
            except OSError:
                self._write_file_secrets({})

    def get_stored_key(self, provider_id: str) -> tuple[str, str]:
        """Look up a persisted key ignoring environment variables.

        Returns ``(key, source)`` where ``source`` is ``"keyring"``, ``"file"``, or ``"none"``.
        """
        if self.has_keyring():
            try:
                val = self._secret_mod.password_lookup_sync(
                    self._schema,
                    {"provider": provider_id},
                    None,
                )
                if isinstance(val, str) and val.strip():
                    return val.strip(), "keyring"
            except Exception:
                logger.debug(
                    "Keyring lookup failed for provider %s; checking file fallback",
                    provider_id,
                )

        file_secrets = self._read_file_secrets()
        stored = file_secrets.get(provider_id, "").strip()
        if stored:
            return stored, "file"
        return "", "none"

    def get_api_key(self, provider_id: str) -> tuple[str, str]:
        """Resolve an API key from env, keyring, or file fallback.

        Returns ``(key, source)`` where ``source`` is one of
        ``{"env", "keyring", "file", "none"}``.
        """
        env_name = self.env_var_name(provider_id)
        if env_name:
            env_val = os.environ.get(env_name, "").strip()
            if env_val:
                return env_val, "env"
        return self.get_stored_key(provider_id)

    def set_api_key(self, provider_id: str, key: str) -> str:
        """Persist ``key`` for ``provider_id``, or clear it when blank.

        Returns ``"keyring"``, ``"file"``, or ``"cleared"``.
        """
        cleaned = (key or "").strip()
        if not cleaned:
            self.delete_api_key(provider_id)
            return "cleared"

        if self.has_keyring():
            try:
                stored = self._secret_mod.password_store_sync(
                    self._schema,
                    {"provider": provider_id},
                    self._secret_mod.COLLECTION_DEFAULT,
                    f"Gsub Translation API Key ({provider_id})",
                    cleaned,
                    None,
                )
                if stored is not False:
                    # Remove any stale plaintext fallback entry for this provider.
                    self._delete_from_file(provider_id)
                    return "keyring"
            except Exception:
                logger.debug(
                    "Keyring store failed for provider %s; using file fallback",
                    provider_id,
                )

        secrets = self._read_file_secrets()
        secrets[provider_id] = cleaned
        self._write_file_secrets(secrets)
        return "file"

    def delete_api_key(self, provider_id: str) -> None:
        """Delete any stored key for ``provider_id`` from keyring and file fallback."""
        if self.has_keyring():
            try:
                self._secret_mod.password_clear_sync(
                    self._schema,
                    {"provider": provider_id},
                    None,
                )
            except Exception:
                logger.debug(
                    "Keyring clear failed for provider %s; continuing with file cleanup",
                    provider_id,
                )
        self._delete_from_file(provider_id)
