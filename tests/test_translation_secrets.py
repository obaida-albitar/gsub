"""Unit tests for SecretStore locking, file deletion, and keyring reconciliation."""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import threading
from typing import Any

import pytest

import gsub.translation.secrets as secrets_mod
from gsub.translation.secrets import SecretStore


class _MockKeyringState:
    """In-memory mock of libsecret with lockable store/lookup/clear controls."""

    def __init__(self) -> None:
        self.db: dict[str, str] = {}
        self.locked = False
        self.fail_store = False
        self.fail_lookup = False
        self.fail_clear = False
        self.store_returns_false = False
        self.store_calls: list[tuple[str, str]] = []
        self.lookup_calls: list[str] = []
        self.clear_calls: list[str] = []
        self._lock = threading.Lock()

    def make_secret_module(self) -> Any:
        state = self

        class _SchemaFlags:
            NONE = 0

        class _AttrType:
            STRING = 0

        class _Schema:
            @staticmethod
            def new(name, flags, attrs):
                return ("schema", name)

        class _SecretMod:
            COLLECTION_DEFAULT = "default"
            Schema = _Schema
            SchemaFlags = _SchemaFlags
            SchemaAttributeType = _AttrType

            @staticmethod
            def password_store_sync(
                schema, attrs, collection, label, password, cancellable
            ):
                provider = attrs["provider"]
                with state._lock:
                    state.store_calls.append((provider, password))
                    if state.locked or state.fail_store:
                        raise RuntimeError("keyring is locked")
                    if state.store_returns_false:
                        return False
                    state.db[provider] = password
                    return True

            @staticmethod
            def password_lookup_sync(schema, attrs, cancellable):
                provider = attrs["provider"]
                with state._lock:
                    state.lookup_calls.append(provider)
                    if state.locked or state.fail_lookup:
                        raise RuntimeError("keyring is locked")
                    return state.db.get(provider)

            @staticmethod
            def password_clear_sync(schema, attrs, cancellable):
                provider = attrs["provider"]
                with state._lock:
                    state.clear_calls.append(provider)
                    if state.locked or state.fail_clear:
                        raise RuntimeError("keyring is locked")
                    return state.db.pop(provider, None) is not None

        return _SecretMod


# ---------------------------------------------------------------------------
# Synchronized file RMW (threads, processes, and no-fcntl fallback)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_concurrent_multithreaded_set_and_delete_no_lost_updates(tmp_path):
    cfg_dir = str(tmp_path / "gsub")
    num_keep = 12
    num_ephemeral = 8
    barrier = threading.Barrier(num_keep + num_ephemeral)
    errors: list[BaseException] = []

    def _writer_keep(idx: int) -> None:
        try:
            # Use separate SecretStore instances pointing at the same config_dir
            # to verify process-level synchronization across instances.
            store = SecretStore(config_dir=cfg_dir, enable_keyring=False)
            barrier.wait(timeout=5.0)
            for rev in range(1, 6):
                assert store.set_api_key(f"keep_{idx}", f"val_{idx}_{rev}") == "file"
        except BaseException as exc:  # pragma: no cover - assertion records failure
            errors.append(exc)

    def _writer_ephemeral(idx: int) -> None:
        try:
            store = SecretStore(config_dir=cfg_dir, enable_keyring=False)
            barrier.wait(timeout=5.0)
            provider = f"temp_{idx}"
            for rev in range(4):
                store.set_api_key(provider, f"tmp_{idx}_{rev}")
                store.delete_api_key(provider)
        except BaseException as exc:  # pragma: no cover - assertion records failure
            errors.append(exc)

    threads = [
        threading.Thread(target=_writer_keep, args=(i,)) for i in range(num_keep)
    ] + [
        threading.Thread(target=_writer_ephemeral, args=(i,))
        for i in range(num_ephemeral)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
        assert not t.is_alive(), "worker thread deadlocked"

    assert not errors

    verifier = SecretStore(config_dir=cfg_dir, enable_keyring=False)
    for idx in range(num_keep):
        assert verifier.get_stored_key(f"keep_{idx}") == (f"val_{idx}_5", "file")
    for idx in range(num_ephemeral):
        assert verifier.get_stored_key(f"temp_{idx}") == ("", "none")

    secrets_path = os.path.join(cfg_dir, "secrets.json")
    lock_path = f"{secrets_path}.lock"
    assert stat.S_IMODE(os.stat(secrets_path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(lock_path).st_mode) == 0o600


@pytest.mark.unit
def test_concurrent_writes_without_fcntl_still_thread_safe(tmp_path, monkeypatch):
    monkeypatch.setattr(secrets_mod, "fcntl", None)
    cfg_dir = str(tmp_path / "gsub")
    providers = [f"prov_{i}" for i in range(10)]
    barrier = threading.Barrier(len(providers))
    errors: list[BaseException] = []

    def _worker(name: str) -> None:
        try:
            store = SecretStore(config_dir=cfg_dir, enable_keyring=False)
            barrier.wait(timeout=5.0)
            for rev in range(5):
                store.set_api_key(name, f"secret_{name}_{rev}")
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(p,)) for p in providers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive()

    assert not errors
    store = SecretStore(config_dir=cfg_dir, enable_keyring=False)
    for p in providers:
        assert store.get_stored_key(p) == (f"secret_{p}_4", "file")


@pytest.mark.unit
@pytest.mark.skipif(secrets_mod.fcntl is None, reason="fcntl unavailable on platform")
def test_cross_process_flock_serializes_concurrent_writers(tmp_path):
    cfg_dir = str(tmp_path / "gsub")
    os.makedirs(cfg_dir, exist_ok=True)
    worker_code = (
        "import sys; "
        "from gsub.translation.secrets import SecretStore; "
        "cfg, prefix, count = sys.argv[1], sys.argv[2], int(sys.argv[3]); "
        "store = SecretStore(config_dir=cfg, enable_keyring=False); "
        "[store.set_api_key(f'{prefix}_{i}', f'k_{prefix}_{i}') for i in range(count)]"
    )
    env = os.environ.copy()
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_root}:{existing_pp}" if existing_pp else repo_root

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", worker_code, cfg_dir, f"p{proc_idx}", "10"],
            env=env,
        )
        for proc_idx in range(3)
    ]
    for proc in procs:
        assert proc.wait(timeout=15.0) == 0

    store = SecretStore(config_dir=cfg_dir, enable_keyring=False)
    for proc_idx in range(3):
        for i in range(10):
            assert store.get_stored_key(f"p{proc_idx}_{i}") == (
                f"k_p{proc_idx}_{i}",
                "file",
            )


# ---------------------------------------------------------------------------
# FileNotFoundError bug in _delete_from_file
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_delete_when_file_missing_does_not_create_secrets_file(tmp_path):
    cfg_dir = str(tmp_path / "gsub")
    secrets_path = os.path.join(cfg_dir, "secrets.json")
    store = SecretStore(config_dir=cfg_dir, enable_keyring=False)

    store.delete_api_key("openai_compat")
    store._delete_from_file("openai_compat")
    assert not os.path.exists(secrets_path)
    assert not os.path.exists(f"{secrets_path}.lock")


@pytest.mark.unit
def test_delete_unlink_file_not_found_race_does_not_recreate_empty_file(
    tmp_path, monkeypatch
):
    cfg_dir = str(tmp_path / "gsub")
    secrets_path = os.path.join(cfg_dir, "secrets.json")
    store = SecretStore(config_dir=cfg_dir, enable_keyring=False)
    store.set_api_key("openai_compat", "sk-race-test")
    assert os.path.isfile(secrets_path)

    real_unlink = os.unlink

    def _racing_unlink(path):
        if os.path.abspath(path) == os.path.abspath(secrets_path):
            # Simulate another actor removing secrets.json right before unlink().
            if os.path.exists(path):
                real_unlink(path)
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", path)
        return real_unlink(path)

    monkeypatch.setattr(secrets_mod.os, "unlink", _racing_unlink)
    store.delete_api_key("openai_compat")

    assert not os.path.exists(secrets_path)
    assert store.get_stored_key("openai_compat") == ("", "none")


@pytest.mark.unit
def test_delete_unlink_other_oserror_wipes_file_contents(tmp_path, monkeypatch):
    cfg_dir = str(tmp_path / "gsub")
    secrets_path = os.path.join(cfg_dir, "secrets.json")
    store = SecretStore(config_dir=cfg_dir, enable_keyring=False)
    store.set_api_key("openai_compat", "sk-must-be-wiped")

    real_unlink = os.unlink

    def _busy_unlink(path):
        if os.path.abspath(path) == os.path.abspath(secrets_path):
            raise OSError(errno.EBUSY, "Device or resource busy", path)
        return real_unlink(path)

    monkeypatch.setattr(secrets_mod.os, "unlink", _busy_unlink)
    store.delete_api_key("openai_compat")

    assert os.path.isfile(secrets_path)
    with open(secrets_path, "r", encoding="utf-8") as f:
        assert json.load(f) == {}
    assert store.get_stored_key("openai_compat") == ("", "none")


# ---------------------------------------------------------------------------
# Keyring-locked shadowing & reconciliation
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_keyring_locked_set_shadowing_and_reconciliation(tmp_path, monkeypatch):
    cfg_dir = str(tmp_path / "gsub")
    secrets_path = os.path.join(cfg_dir, "secrets.json")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    kr = _MockKeyringState()
    monkeypatch.setattr(secrets_mod, "_import_secret_module", kr.make_secret_module)
    store = SecretStore(config_dir=cfg_dir, enable_keyring=True)

    # 1. Store v1 in unlocked keyring.
    assert store.set_api_key("openai_compat", "v1") == "keyring"
    assert kr.db["openai_compat"] == "v1"
    assert not os.path.exists(secrets_path)

    # 2. Lock keyring and update to v2 -> falls back to file with pending "set".
    kr.locked = True
    assert store.set_api_key("openai_compat", "v2") == "file"
    assert kr.db["openai_compat"] == "v1"
    assert os.path.isfile(secrets_path)
    assert stat.S_IMODE(os.stat(secrets_path).st_mode) == 0o600
    with open(secrets_path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    assert raw["openai_compat"] == "v2"
    assert raw["_pending_keyring_ops"] == {"openai_compat": "set"}

    # Reserved metadata key is never exposed as a provider key.
    assert store.get_stored_key("_pending_keyring_ops") == ("", "none")
    assert "_pending_keyring_ops" not in store._read_file_secrets()

    # 3. While keyring is still locked (and even if lookup works while store fails),
    #    get_stored_key returns v2 from file instead of stale v1!
    assert store.get_stored_key("openai_compat") == ("v2", "file")
    kr.locked = False
    kr.fail_store = True
    assert store.get_stored_key("openai_compat") == ("v2", "file")
    kr.fail_store = False

    # 4. Keyring unlocks -> get_stored_key flushes v2 to keyring, removes plaintext
    #    fallback & pending op, unlinks secrets.json, and returns ("v2", "keyring").
    assert store.get_stored_key("openai_compat") == ("v2", "keyring")
    assert kr.db["openai_compat"] == "v2"
    assert not os.path.exists(secrets_path)

    # 5. Subsequent lookups come cleanly from keyring.
    assert store.get_api_key("openai_compat") == ("v2", "keyring")


@pytest.mark.unit
def test_keyring_locked_delete_shadowing_and_reconciliation(tmp_path, monkeypatch):
    cfg_dir = str(tmp_path / "gsub")
    secrets_path = os.path.join(cfg_dir, "secrets.json")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    kr = _MockKeyringState()
    monkeypatch.setattr(secrets_mod, "_import_secret_module", kr.make_secret_module)
    store = SecretStore(config_dir=cfg_dir, enable_keyring=True)

    # 1. Store v1 in unlocked keyring.
    assert store.set_api_key("gemini", "v1") == "keyring"
    assert kr.db["gemini"] == "v1"

    # 2. Lock keyring and delete -> records pending "delete" in secrets.json.
    kr.locked = True
    store.delete_api_key("gemini")
    assert kr.db["gemini"] == "v1"  # still stale in locked keyring
    assert os.path.isfile(secrets_path)
    with open(secrets_path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    assert "gemini" not in raw
    assert raw["_pending_keyring_ops"] == {"gemini": "delete"}

    # 3. While still locked (or if lookup works while clear still fails), returns none.
    assert store.get_stored_key("gemini") == ("", "none")
    kr.locked = False
    kr.fail_clear = True
    assert store.get_stored_key("gemini") == ("", "none")
    assert kr.db["gemini"] == "v1"
    kr.fail_clear = False

    # 4. Keyring unlocks -> get_stored_key clears stale v1 from keyring, removes
    #    pending op, unlinks secrets.json, and returns ("", "none").
    assert store.get_stored_key("gemini") == ("", "none")
    assert "gemini" not in kr.db
    assert not os.path.exists(secrets_path)

    # 5. Subsequent lookup stays none.
    assert store.get_api_key("gemini") == ("", "none")


@pytest.mark.unit
def test_keyring_pending_transitions_and_direct_recovery(tmp_path, monkeypatch):
    cfg_dir = str(tmp_path / "gsub")
    secrets_path = os.path.join(cfg_dir, "secrets.json")

    kr = _MockKeyringState()
    monkeypatch.setattr(secrets_mod, "_import_secret_module", kr.make_secret_module)
    store = SecretStore(config_dir=cfg_dir, enable_keyring=True)

    # Case A: locked set -> locked delete -> unlock -> deleted from keyring.
    store.set_api_key("openai_compat", "v1")
    kr.locked = True
    assert store.set_api_key("openai_compat", "v2") == "file"
    store.delete_api_key("openai_compat")
    with open(secrets_path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    assert "openai_compat" not in raw
    assert raw["_pending_keyring_ops"] == {"openai_compat": "delete"}
    kr.locked = False
    assert store.get_stored_key("openai_compat") == ("", "none")
    assert "openai_compat" not in kr.db
    assert not os.path.exists(secrets_path)

    # Case B: locked delete -> locked set -> unlock -> flushed to keyring.
    store.set_api_key("openai_compat", "v1")
    kr.locked = True
    store.delete_api_key("openai_compat")
    assert store.set_api_key("openai_compat", "v3") == "file"
    kr.locked = False
    assert store.get_stored_key("openai_compat") == ("v3", "keyring")
    assert kr.db["openai_compat"] == "v3"
    assert not os.path.exists(secrets_path)

    # Case C: locked delete -> unlock -> direct set_api_key clears pending op cleanly.
    kr.locked = True
    store.delete_api_key("openai_compat")
    assert os.path.isfile(secrets_path)
    kr.locked = False
    assert store.set_api_key("openai_compat", "v4") == "keyring"
    assert kr.db["openai_compat"] == "v4"
    assert not os.path.exists(secrets_path)
    assert store.get_stored_key("openai_compat") == ("v4", "keyring")

    # Case D: locked set -> unlock -> direct delete_api_key clears pending op & file.
    kr.locked = True
    assert store.set_api_key("openai_compat", "v5") == "file"
    assert os.path.isfile(secrets_path)
    kr.locked = False
    store.delete_api_key("openai_compat")
    assert "openai_compat" not in kr.db
    assert not os.path.exists(secrets_path)
    assert store.get_stored_key("openai_compat") == ("", "none")


@pytest.mark.unit
def test_keyring_reconciliation_preserves_other_providers_in_file(tmp_path, monkeypatch):
    cfg_dir = str(tmp_path / "gsub")
    secrets_path = os.path.join(cfg_dir, "secrets.json")

    kr = _MockKeyringState()
    monkeypatch.setattr(secrets_mod, "_import_secret_module", kr.make_secret_module)
    store = SecretStore(config_dir=cfg_dir, enable_keyring=True)

    store.set_api_key("openai_compat", "oai-v1")
    store.set_api_key("gemini", "gem-v1")

    kr.locked = True
    store.set_api_key("openai_compat", "oai-v2")
    store.delete_api_key("gemini")

    with open(secrets_path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    assert raw == {
        "openai_compat": "oai-v2",
        "_pending_keyring_ops": {
            "openai_compat": "set",
            "gemini": "delete",
        },
    }

    # Unlock and reconcile only openai_compat -> gemini pending delete stays intact.
    kr.locked = False
    assert store.get_stored_key("openai_compat") == ("oai-v2", "keyring")
    assert kr.db["openai_compat"] == "oai-v2"
    assert os.path.isfile(secrets_path)
    with open(secrets_path, "r", encoding="utf-8") as f:
        raw_after_one = json.load(f)
    assert raw_after_one == {"_pending_keyring_ops": {"gemini": "delete"}}

    # Reconcile gemini -> now both keys and pending ops are empty, so file is unlinked.
    assert store.get_stored_key("gemini") == ("", "none")
    assert "gemini" not in kr.db
    assert not os.path.exists(secrets_path)


@pytest.mark.unit
def test_keyring_store_returning_false_triggers_pending_set(tmp_path, monkeypatch):
    cfg_dir = str(tmp_path / "gsub")
    secrets_path = os.path.join(cfg_dir, "secrets.json")

    kr = _MockKeyringState()
    monkeypatch.setattr(secrets_mod, "_import_secret_module", kr.make_secret_module)
    store = SecretStore(config_dir=cfg_dir, enable_keyring=True)

    assert store.set_api_key("deepl", "v1") == "keyring"
    kr.store_returns_false = True
    assert store.set_api_key("deepl", "v2") == "file"
    assert store.get_stored_key("deepl") == ("v2", "file")

    kr.store_returns_false = False
    assert store.get_stored_key("deepl") == ("v2", "keyring")
    assert kr.db["deepl"] == "v2"
    assert not os.path.exists(secrets_path)


@pytest.mark.unit
def test_concurrent_reconciliation_on_unlock_is_safe(tmp_path, monkeypatch):
    cfg_dir = str(tmp_path / "gsub")
    secrets_path = os.path.join(cfg_dir, "secrets.json")

    kr = _MockKeyringState()
    monkeypatch.setattr(secrets_mod, "_import_secret_module", kr.make_secret_module)
    store = SecretStore(config_dir=cfg_dir, enable_keyring=True)

    store.set_api_key("openai_compat", "v1")
    kr.locked = True
    store.set_api_key("openai_compat", "v2")
    kr.locked = False

    n_threads = 8
    barrier = threading.Barrier(n_threads)
    results: list[tuple[str, str]] = []
    errors: list[BaseException] = []
    res_lock = threading.Lock()

    def _reader() -> None:
        try:
            barrier.wait(timeout=5.0)
            val = store.get_stored_key("openai_compat")
            with res_lock:
                results.append(val)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_reader) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
        assert not t.is_alive()

    assert not errors
    assert results == [("v2", "keyring")] * n_threads
    assert kr.db["openai_compat"] == "v2"
    assert not os.path.exists(secrets_path)


@pytest.mark.unit
def test_malformed_pending_metadata_and_no_secret_logging(
    tmp_path, monkeypatch, caplog
):
    cfg_dir = str(tmp_path / "gsub")
    os.makedirs(cfg_dir, exist_ok=True)
    secrets_path = os.path.join(cfg_dir, "secrets.json")
    secret_val = "sk-never-log-this-reconciliation-token"

    # Write malformed pending metadata alongside a real key.
    with open(secrets_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "openai_compat": secret_val,
                "_pending_keyring_ops": {
                    "openai_compat": "bogus_op",
                    "gemini": "set",  # missing file key -> cleaned up gracefully
                },
            },
            f,
        )

    kr = _MockKeyringState()
    kr.locked = True
    monkeypatch.setattr(secrets_mod, "_import_secret_module", kr.make_secret_module)
    store = SecretStore(config_dir=cfg_dir, enable_keyring=True)

    with caplog.at_level("DEBUG", logger="gsub.translation.secrets"):
        # Bogus op is ignored; falls back to file key.
        assert store.get_stored_key("openai_compat") == (secret_val, "file")
        # Pending "set" with missing file key is cleaned up without crashing.
        assert store.get_stored_key("gemini") == ("", "none")

    assert secret_val not in caplog.text
