"""
backend/result_store.py

Lightweight, UUID-validated temporary JSON store with TTL expiry and
atomic writes. Designed for Render Free (1 worker, 2 threads,
--max-requests 100) so extracted results survive worker restarts
without adding Redis or a database.
"""

import json
import os
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, Optional

from backend.config import get_config


_LOCK = threading.Lock()


def _normalize_id(result_id: str) -> Optional[str]:
    """Validate result_id strictly as a UUID and return canonical hex form."""
    if not isinstance(result_id, str):
        return None
    raw = result_id.strip()
    if not raw:
        return None
    try:
        parsed = uuid.UUID(raw)
    except (ValueError, AttributeError):
        return None
    return parsed.hex


def _ensure_store_dir(store_dir: str) -> None:
    os.makedirs(store_dir, mode=0o700, exist_ok=True)


def _result_path(store_dir: str, canonical_id: str) -> str:
    return os.path.join(store_dir, f"{canonical_id}.json")


def prune_expired(store_dir: Optional[str] = None, ttl_seconds: Optional[int] = None) -> int:
    """Delete expired result files safely. Returns count removed."""
    cfg = get_config()
    directory = store_dir or cfg.RESULT_STORE_DIR
    ttl = ttl_seconds if ttl_seconds is not None else cfg.RESULT_TTL_SECONDS

    if not os.path.isdir(directory):
        return 0

    now = time.time()
    removed = 0
    for entry in os.listdir(directory):
        if not entry.endswith(".json"):
            continue
        path = os.path.join(directory, entry)
        try:
            age = now - os.path.getmtime(path)
            if age > ttl:
                os.remove(path)
                removed += 1
        except OSError:
            continue
    return removed


def save_result(
    payload: Dict[str, Any],
    result_id: Optional[str] = None,
    store_dir: Optional[str] = None,
    ttl_seconds: Optional[int] = None,
) -> str:
    """Persist payload atomically and return its canonical UUID string."""
    cfg = get_config()
    directory = store_dir or cfg.RESULT_STORE_DIR
    ttl = ttl_seconds if ttl_seconds is not None else cfg.RESULT_TTL_SECONDS

    canonical_id = _normalize_id(result_id) if result_id else uuid.uuid4().hex
    if not canonical_id:
        raise ValueError("Invalid result_id format.")

    record = {
        "result_id": canonical_id,
        "created_at": time.time(),
        "expires_at": time.time() + ttl,
        "payload": payload,
    }

    with _LOCK:
        _ensure_store_dir(directory)
        prune_expired(directory, ttl)

        target_path = _result_path(directory, canonical_id)
        fd, tmp_path = tempfile.mkstemp(prefix=f"{canonical_id}_", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle, ensure_ascii=False)
            os.replace(tmp_path, target_path)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise

    return canonical_id


def load_result(
    result_id: str,
    store_dir: Optional[str] = None,
    ttl_seconds: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Load a valid, non-expired result payload, or return None."""
    canonical_id = _normalize_id(result_id)
    if not canonical_id:
        return None

    cfg = get_config()
    directory = store_dir or cfg.RESULT_STORE_DIR
    ttl = ttl_seconds if ttl_seconds is not None else cfg.RESULT_TTL_SECONDS

    with _LOCK:
        prune_expired(directory, ttl)
        path = _result_path(directory, canonical_id)
        if not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as handle:
                record = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return None

        if not isinstance(record, dict):
            return None
        expires_at = record.get("expires_at")
        if isinstance(expires_at, (int, float)) and time.time() > expires_at:
            try:
                os.remove(path)
            except OSError:
                pass
            return None
        payload = record.get("payload")
        return payload if isinstance(payload, dict) else None


def is_valid_result_id(result_id: str) -> bool:
    return _normalize_id(result_id) is not None
