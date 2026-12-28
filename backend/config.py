"""
backend/config.py

Centralized configuration for the extraction engine.

STRICT RULE: This module contains ONLY settings/constants — no
business logic, no extraction logic, no Flask routes. app.py reads
from here instead of hardcoding values inline.

.env loading is OPTIONAL: if python-dotenv isn't installed or no
.env file exists, sensible defaults are used and nothing breaks.
"""

import os
import secrets
import tempfile
import warnings

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    # python-dotenv not installed — fall back to plain os.environ /
    # defaults below. Not a hard dependency for this project.
    pass


def _get_positive_int_env(name, default):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        warnings.warn(
            f"Invalid integer value for {name} ({raw!r}); using default {default}.",
            RuntimeWarning,
            stacklevel=2,
        )
        return default
    if value <= 0:
        warnings.warn(
            f"{name} must be a positive integer (got {value}); using default {default}.",
            RuntimeWarning,
            stacklevel=2,
        )
        return default
    return value


class Config:
    # ------------------------------------------------------------
    # Flask
    # ------------------------------------------------------------
    _env_secret = os.getenv("FLASK_SECRET_KEY", "").strip()
    if _env_secret:
        SECRET_KEY = _env_secret
    else:
        SECRET_KEY = secrets.token_hex(32)
        warnings.warn(
            "FLASK_SECRET_KEY is not set or is blank; using an ephemeral random secret key. "
            "Set FLASK_SECRET_KEY in the Render Environment Variables dashboard.",
            RuntimeWarning,
            stacklevel=2,
        )
    DEBUG = os.getenv("FLASK_DEBUG", "false").lower() in ("1", "true", "yes")

    # ------------------------------------------------------------
    # Uploads
    # ------------------------------------------------------------
    UPLOAD_FOLDER = os.getenv("UPLOAD_FOLDER", "uploads")
    MAX_CONTENT_LENGTH = _get_positive_int_env("MAX_CONTENT_LENGTH", 16 * 1024 * 1024)  # 16 MB
    ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "tif", "tiff", "bmp", "pdf"}

    # ------------------------------------------------------------
    # Extraction engine behavior
    # ------------------------------------------------------------
    # Max number of fields accepted in a single /extract request,
    # to prevent abuse via an unbounded 'fields' list.
    MAX_REQUESTED_FIELDS = _get_positive_int_env("MAX_REQUESTED_FIELDS", 50)

    # If True, unknown/custom field names fall back to generic
    # label-based extraction (extractor.extract_custom_field).
    # If False, unknown fields are silently dropped from the response.
    ALLOW_CUSTOM_FIELDS = os.getenv("ALLOW_CUSTOM_FIELDS", "true").lower() in ("1", "true", "yes")

    # ------------------------------------------------------------
    # AI/LLM-assisted structured analysis (Gemini REST API)
    # ------------------------------------------------------------
    GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
    GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    GEMINI_TIMEOUT = _get_positive_int_env("GEMINI_TIMEOUT", 20)
    _use_gemini_env = os.getenv("USE_GEMINI")
    if _use_gemini_env is None or not _use_gemini_env.strip():
        USE_GEMINI = bool(GEMINI_API_KEY)
    else:
        USE_GEMINI = _use_gemini_env.strip().lower() in ("1", "true", "yes")

    # Legacy placeholders kept for backward compatibility
    USE_LLM_FALLBACK = os.getenv("USE_LLM_FALLBACK", "false").lower() in ("1", "true", "yes")
    LLM_PROVIDER = os.getenv("LLM_PROVIDER", "")
    LLM_API_KEY = os.getenv("LLM_API_KEY", "")

    # ------------------------------------------------------------
    # Temporary result store & Excel export guardrails
    # ------------------------------------------------------------
    RESULT_STORE_DIR = os.getenv(
        "RESULT_STORE_DIR",
        os.path.join(tempfile.gettempdir(), "doc_extractor_results"),
    )
    RESULT_TTL_SECONDS = _get_positive_int_env("RESULT_TTL_SECONDS", 1800)  # 30 minutes
    MAX_EXPORT_SHEETS = _get_positive_int_env("MAX_EXPORT_SHEETS", 10)
    MAX_EXPORT_ROWS = _get_positive_int_env("MAX_EXPORT_ROWS", 500)
    MAX_EXPORT_COLS = _get_positive_int_env("MAX_EXPORT_COLS", 40)
    MAX_EXPORT_CELL_LENGTH = _get_positive_int_env("MAX_EXPORT_CELL_LENGTH", 5000)


def get_config():
    """Single accessor so callers don't import the class name directly."""
    return Config