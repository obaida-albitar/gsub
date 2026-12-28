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
import threading
import weakref
from typing import Any, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms without fcntl
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

PROVIDER_ENV_VARS: dict[str, str] = {
    "openai_compat": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "deepl": "DEEPL_API_KEY",
    "libretranslate": "LIBRETRANSLATE_API_KEY",
}

_SECRET_SCHEMA_NAME = "io.github.obaidaalbitar.gsub.TranslationApiKey"
_SECRETS_FILENAME = "secrets.json"
_PENDING_KEYRING_OPS_KEY = "_pending_keyring_ops"
_PENDING_OP_SET = "set"
_PENDING_OP_DELETE = "delete"
_VALID_PENDING_OPS = frozenset({_PENDING_OP_SET, _PENDING_OP_DELETE})


class _PathLock:
    """Weak-referenceable wrapper around a process-level threading.Lock."""

    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: weakref.WeakValueDictionary[str, _PathLock] = weakref.WeakValueDictionary()


def _get_path_lock(canonical_lock_path: str) -> _PathLock:
    with _PATH_LOCKS_GUARD:
        entry = _PATH_LOCKS.get(canonical_lock_path)
        if entry is None:
            entry = _PathLock()
            _PATH_LOCKS[canonical_lock_path] = entry
        return entry


class _SecretsFileLock:
    """Synchronize secrets file access with a process lock and cross-process flock."""

    def __init__(self, secrets_path: str, *, shared: bool = False) -> None:
        self._secrets_path = os.path.abspath(secrets_path)
        self._lock_path = f"{self._secrets_path}.lock"
        self._shared = shared
        self._path_lock: Optional[_PathLock] = None
        self._fd: Optional[int] = None

    def _acquire_flock(self, *, create_dir: bool) -> None:
        if fcntl is None or self._fd is not None:
            return
        parent = os.path.dirname(self._lock_path)
        if create_dir:
            os.makedirs(parent, exist_ok=True)
        elif not os.path.isdir(parent):
            return
        if (
            not create_dir
            and not os.path.exists(self._secrets_path)
            and not os.path.exists(self._lock_path)
        ):
            return

        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            lock_op = fcntl.LOCK_SH if self._shared else fcntl.LOCK_EX
            fcntl.flock(fd, lock_op)
        except Exception:
            os.close(fd)
            raise
        self._fd = fd

    def ensure_exclusive_flock(self, *, create_dir: bool = True) -> None:
        """Ensure an exclusive cross-process flock is held before mutating disk state."""
        if self._shared:
            raise RuntimeError("Cannot ensure exclusive flock on a shared lock")
        self._acquire_flock(create_dir=create_dir)

    def __enter__(self) -> _SecretsFileLock:
        path_lock = _get_path_lock(self._lock_path)
        path_lock.lock.acquire()
        self._path_lock = path_lock
        try:
            self._acquire_flock(create_dir=False)
        except Exception:
            path_lock.lock.release()
            self._path_lock = None
            raise
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            if self._fd is not None:
                fd = self._fd
                self._fd = None
                try:
                    if fcntl is not None:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                finally:
                    os.close(fd)
        finally:
            if self._path_lock is not None:
                path_lock = self._path_lock
                self._path_lock = None
                path_lock.lock.release()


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

    def _file_lock(self, *, shared: bool = False) -> _SecretsFileLock:
        return _SecretsFileLock(self._secrets_file_path(), shared=shared)

    def _keyring_lookup(self, provider_id: str) -> tuple[bool, str]:
        try:
            val = self._secret_mod.password_lookup_sync(
                self._schema,
                {"provider": provider_id},
                None,
            )
            if isinstance(val, str) and val.strip():
                return True, val.strip()
            return True, ""
        except Exception:
            logger.debug(
                "Keyring lookup failed for provider %s; checking file fallback",
                provider_id,
            )
            return False, ""

    def _keyring_store(self, provider_id: str, key: str) -> bool:
        try:
            stored = self._secret_mod.password_store_sync(
                self._schema,
                {"provider": provider_id},
                self._secret_mod.COLLECTION_DEFAULT,
                f"Gsub Translation API Key ({provider_id})",
                key,
                None,
            )
            if stored is False:
                logger.debug(
                    "Keyring store returned False for provider %s; using file fallback",
                    provider_id,
                )
                return False
            return True
        except Exception:
            logger.debug(
                "Keyring store failed for provider %s; using file fallback",
                provider_id,
            )
            return False

    def _keyring_clear(self, provider_id: str) -> bool:
        try:
            self._secret_mod.password_clear_sync(
                self._schema,
                {"provider": provider_id},
                None,
            )
            return True
        except Exception:
            logger.debug(
                "Keyring clear failed for provider %s; continuing with file cleanup",
                provider_id,
            )
            return False

    def _read_file_state_unlocked(self) -> tuple[dict[str, str], dict[str, str]]:
        path = self._secrets_file_path()
        if not os.path.isfile(path):
            return {}, {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {}, {}
            keys: dict[str, str] = {}
            pending_ops: dict[str, str] = {}
            raw_pending = data.get(_PENDING_KEYRING_OPS_KEY)
            if isinstance(raw_pending, dict):
                for provider_id, op in raw_pending.items():
                    if (
                        isinstance(provider_id, str)
                        and provider_id != _PENDING_KEYRING_OPS_KEY
                        and isinstance(op, str)
                        and op in _VALID_PENDING_OPS
                    ):
                        pending_ops[provider_id] = op
            for k, v in data.items():
                if (
                    isinstance(k, str)
                    and k != _PENDING_KEYRING_OPS_KEY
                    and isinstance(v, str)
                    and v.strip()
                ):
                    keys[k] = v.strip()
            return keys, pending_ops
        except (OSError, json.JSONDecodeError):
            logger.debug("Failed reading fallback secrets file")
            return {}, {}

    def _write_raw_file_unlocked(self, data: dict[str, Any]) -> None:
        path = self._secrets_file_path()
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        payload = json.dumps(data, indent=2, sort_keys=True)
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

    def _unlink_secrets_file_unlocked(self) -> None:
        path = self._secrets_file_path()
        try:
            os.unlink(path)
        except FileNotFoundError:
            return
        except OSError:
            self._write_raw_file_unlocked({})

    def _write_file_state_unlocked(
        self,
        keys: dict[str, str],
        pending_ops: dict[str, str],
    ) -> None:
        clean_keys = {
            str(k): str(v).strip()
            for k, v in keys.items()
            if isinstance(k, str)
            and k != _PENDING_KEYRING_OPS_KEY
            and isinstance(v, str)
            and v.strip()
        }
        clean_pending = {
            str(k): v
            for k, v in pending_ops.items()
            if isinstance(k, str)
            and k != _PENDING_KEYRING_OPS_KEY
            and v in _VALID_PENDING_OPS
        }
        if not clean_keys and not clean_pending:
            self._unlink_secrets_file_unlocked()
            return
        payload: dict[str, Any] = dict(clean_keys)
        if clean_pending:
            payload[_PENDING_KEYRING_OPS_KEY] = clean_pending
        self._write_raw_file_unlocked(payload)

    def _delete_from_file_unlocked(
        self,
        provider_id: str,
        *,
        clear_pending: bool = False,
        lock: Optional[_SecretsFileLock] = None,
    ) -> None:
        path = self._secrets_file_path()
        if lock is not None and (
            os.path.exists(path) or os.path.exists(f"{path}.lock")
        ):
            lock.ensure_exclusive_flock(create_dir=False)
        keys, pending_ops = self._read_file_state_unlocked()
        had_key = provider_id in keys
        had_pending = clear_pending and provider_id in pending_ops
        if not had_key and not had_pending:
            return
        keys.pop(provider_id, None)
        if clear_pending:
            pending_ops.pop(provider_id, None)
        self._write_file_state_unlocked(keys, pending_ops)

    def _read_file_secrets(self) -> dict[str, str]:
        with self._file_lock(shared=True):
            keys, _pending_ops = self._read_file_state_unlocked()
            return keys

    def _write_file_secrets(self, secrets: dict[str, str]) -> None:
        with self._file_lock(shared=False) as lock:
            lock.ensure_exclusive_flock(create_dir=True)
            self._write_raw_file_unlocked(secrets)

    def _delete_from_file(self, provider_id: str) -> None:
        with self._file_lock(shared=False) as lock:
            self._delete_from_file_unlocked(provider_id, lock=lock)

    def get_stored_key(self, provider_id: str) -> tuple[str, str]:
        """Look up a persisted key ignoring environment variables.

        Returns ``(key, source)`` where ``source`` is ``"keyring"``, ``"file"``, or ``"none"``.
        """
        has_keyring = self.has_keyring()

        with self._file_lock(shared=True):
            file_secrets, pending_ops = self._read_file_state_unlocked()
            pending_op = pending_ops.get(provider_id) if has_keyring else None
            if pending_op is None:
                if has_keyring:
                    ok, val = self._keyring_lookup(provider_id)
                    if ok and val:
                        return val, "keyring"
                stored = file_secrets.get(provider_id, "").strip()
                if stored:
                    return stored, "file"
                return "", "none"

        # A pending keyring reconciliation entry exists for this provider;
        # acquire an exclusive lock and re-read state before reconciling.
        with self._file_lock(shared=False) as lock:
            path = self._secrets_file_path()
            if os.path.exists(path) or os.path.exists(f"{path}.lock"):
                lock.ensure_exclusive_flock(create_dir=False)
            file_secrets, pending_ops = self._read_file_state_unlocked()
            pending_op = pending_ops.get(provider_id)
            if pending_op == _PENDING_OP_SET:
                stored = file_secrets.get(provider_id, "").strip()
                if not stored:
                    pending_ops.pop(provider_id, None)
                    self._write_file_state_unlocked(file_secrets, pending_ops)
                else:
                    if self._keyring_store(provider_id, stored):
                        file_secrets.pop(provider_id, None)
                        pending_ops.pop(provider_id, None)
                        self._write_file_state_unlocked(file_secrets, pending_ops)
                        return stored, "keyring"
                    return stored, "file"
            elif pending_op == _PENDING_OP_DELETE:
                if self._keyring_clear(provider_id):
                    file_secrets.pop(provider_id, None)
                    pending_ops.pop(provider_id, None)
                    self._write_file_state_unlocked(file_secrets, pending_ops)
                return "", "none"

            # Pending op was resolved concurrently before exclusive lock acquisition.
            if has_keyring:
                ok, val = self._keyring_lookup(provider_id)
                if ok and val:
                    return val, "keyring"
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
            with self._file_lock(shared=False) as lock:
                if self._keyring_store(provider_id, cleaned):
                    # Remove any stale plaintext fallback or pending op for this provider.
                    self._delete_from_file_unlocked(
                        provider_id,
                        clear_pending=True,
                        lock=lock,
                    )
                    return "keyring"

                lock.ensure_exclusive_flock(create_dir=True)
                keys, pending_ops = self._read_file_state_unlocked()
                keys[provider_id] = cleaned
                pending_ops[provider_id] = _PENDING_OP_SET
                self._write_file_state_unlocked(keys, pending_ops)
                return "file"

        with self._file_lock(shared=False) as lock:
            lock.ensure_exclusive_flock(create_dir=True)
            keys, pending_ops = self._read_file_state_unlocked()
            keys[provider_id] = cleaned
            pending_ops.pop(provider_id, None)
            self._write_file_state_unlocked(keys, pending_ops)
            return "file"

    def delete_api_key(self, provider_id: str) -> None:
        """Delete any stored key for ``provider_id`` from keyring and file fallback."""
        if self.has_keyring():
            with self._file_lock(shared=False) as lock:
                if self._keyring_clear(provider_id):
                    self._delete_from_file_unlocked(
                        provider_id,
                        clear_pending=True,
                        lock=lock,
                    )
                    return

                lock.ensure_exclusive_flock(create_dir=True)
                keys, pending_ops = self._read_file_state_unlocked()
                keys.pop(provider_id, None)
                pending_ops[provider_id] = _PENDING_OP_DELETE
                self._write_file_state_unlocked(keys, pending_ops)
                return

        with self._file_lock(shared=False) as lock:
            path = self._secrets_file_path()
            if os.path.exists(path) or os.path.exists(f"{path}.lock"):
                lock.ensure_exclusive_flock(create_dir=False)
            keys, pending_ops = self._read_file_state_unlocked()
            had_key = provider_id in keys
            had_pending_set = pending_ops.get(provider_id) == _PENDING_OP_SET
            if not had_key and not had_pending_set:
                return
            keys.pop(provider_id, None)
            if had_pending_set:
                pending_ops.pop(provider_id, None)
            self._write_file_state_unlocked(keys, pending_ops)
