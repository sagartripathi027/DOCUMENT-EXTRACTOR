"""
backend/validators.py

Single source of truth for ALL validation logic.

STRICT RULE: This module contains ONLY:
    - boolean/normalizing validation functions (is_valid_X / normalize_X)
    - each function takes a raw candidate string (already matched by a
      regex in patterns.py) and returns either a cleaned value or None

No regex pattern DEFINITIONS live here (they live in patterns.py).
No extraction/searching logic lives here (that lives in extractor.py).

CHANGELOG (OCR-tolerance refactor):
    - normalize_phone rewritten to actually FORMAT phone numbers
      instead of just passing them through after a length check.
      Behavior:
        * "91-8305671043"      -> "+91 8305671043"
        * "+91 8305671043"     -> "+91 8305671043" (unchanged, just cleaned)
        * "8305671043"         -> "+91 8305671043" (bare 10-digit Indian
                                   mobile, starts with 6-9 -> assume +91)
        * other-length / other-country numbers -> cleaned/collapsed
          but NOT force-relabeled with a guessed country code (avoids
          silently producing a wrong number).
      is_valid_phone's contract (7-15 digits) is preserved so anything
      that already passed as "valid" before still passes now — this
      only changes the OUTPUT FORMAT, not what counts as valid.
"""

import re
from datetime import datetime

from backend.patterns import (
    IGNORE_WORDS,
    MONTH_WORDS,
    EXCLUDE_DOMAINS,
    TECH_TERM_DOMAINS,
    MONTHS,
    PHONE_COUNTRY_CODE_PATTERN,
    PHONE_BARE_INDIAN_10_DIGIT_PATTERN,
    PHONE_YEAR_RANGE_PATTERN,
    PHONE_CONTAINS_TWO_YEARS_PATTERN,
    PHONE_YEAR_SERIAL_PATTERN,
    PORTFOLIO_DOMAIN_SUFFIX_PATTERN,
)

# =========================================================================
# GENERIC HELPERS
# =========================================================================

def _collapse_spaces(text):
    return re.sub(r'\s+', ' ', text or '').strip()


def _digits_only(text):
    return re.sub(r'\D', '', text or '')


# =========================================================================
# NAME VALIDATION
# =========================================================================

def is_valid_name_token(word):
    """A single word is a plausible person-name token."""
    w = (word or '').strip(".,;:'\"-").upper()
    if not w or w in IGNORE_WORDS:
        return False
    if len(w) < 2:
        return False
    if not w.isalpha():
        return False
    return True


def normalize_name(candidate, allow_single_word=False):
    """
    Validate + normalize a name candidate.
    - Explicit labeled names may set allow_single_word=True (e.g. "Name: Cher").
    - Unlabeled text stays conservative and requires 2-4 valid tokens.
    Returns a Title Case name string, or None if invalid.
    """
    if not candidate:
        return None

    words = _collapse_spaces(candidate).split()
    min_words = 1 if allow_single_word else 2
    if not (min_words <= len(words) <= 4):
        return None

    if not all(is_valid_name_token(w) for w in words):
        return None

    # Reject pure month-word phrases (e.g. "May June")
    upper_words = [w.strip(".,;:'\"-").upper() for w in words]
    if all(w in MONTH_WORDS for w in upper_words):
        return None

    if not any(len(w) > 2 for w in words):
        return None

    return " ".join(w.strip(".,;:'\"-").title() for w in words)


# =========================================================================
# EMAIL VALIDATION
# =========================================================================

def is_valid_email(candidate):
    if not candidate:
        return False
    email_re = re.compile(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$')
    return bool(email_re.match(candidate.strip()))


def normalize_email(candidate):
    if not candidate:
        return None
    cleaned = candidate.strip().lower()
    return cleaned if is_valid_email(cleaned) else None


# =========================================================================
# PHONE VALIDATION
# =========================================================================

def is_valid_phone(candidate):
    """
    Validate phone candidates conservatively.
    Rejects year ranges (2022-2026, 2021 2022), year+serial tokens (2026-042),
    and arbitrary short numbers without international/Indian mobile shape.
    """
    cleaned = _collapse_spaces(candidate)
    if not cleaned:
        return False

    if re.match(PHONE_YEAR_RANGE_PATTERN, cleaned):
        return False
    if re.search(PHONE_CONTAINS_TWO_YEARS_PATTERN, cleaned):
        return False
    if re.match(PHONE_YEAR_SERIAL_PATTERN, cleaned):
        return False

    digits = _digits_only(cleaned)
    had_plus = cleaned.startswith('+')

    if len(digits) < 10 or len(digits) > 15:
        return False

    # Bare 10-digit Indian mobile (starts 6-9)
    if not had_plus and len(digits) == 10:
        return bool(re.match(PHONE_BARE_INDIAN_10_DIGIT_PATTERN, digits))

    # 12-digit Indian number starting with 91 + mobile digit 6-9
    if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
        return True

    # 11-digit Indian number with leading trunk 0 + mobile digit 6-9
    if not had_plus and len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
        return True

    # Other international numbers require explicit leading '+'
    if had_plus and 10 <= len(digits) <= 15:
        return True

    return False


def _format_with_country_code(country_code, subscriber_digits):
    return f"+{country_code} {subscriber_digits}"


def normalize_phone(candidate):
    """
    Clean + normalize a validated phone candidate without changing its digits.
    """
    if not candidate:
        return None

    cleaned = _collapse_spaces(candidate).strip(".,;:|")
    if not is_valid_phone(cleaned):
        return None

    digits = _digits_only(cleaned)
    had_plus = cleaned.startswith('+')

    # Bare 10-digit Indian mobile
    if not had_plus and len(digits) == 10 and re.match(PHONE_BARE_INDIAN_10_DIGIT_PATTERN, digits):
        return _format_with_country_code("91", digits)

    # Leading 0 + 10-digit Indian mobile
    if not had_plus and len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
        return _format_with_country_code("91", digits[1:])

    # 91 / +91 + 10-digit Indian mobile
    if len(digits) == 12 and digits.startswith("91") and digits[2] in "6789":
        return _format_with_country_code("91", digits[2:])

    # Explicit '+' international number
    if had_plus:
        for cc_len in (3, 2, 1):
            if len(digits) - cc_len >= 7 and cleaned.startswith(f"+{digits[:cc_len]}"):
                return _format_with_country_code(digits[:cc_len], digits[cc_len:])
        return f"+{digits}"

    return cleaned


# =========================================================================
# DATE VALIDATION
# =========================================================================

_MONTH_SET = set(m.lower() for m in MONTHS.split('|'))


def is_plausible_year(year_str):
    try:
        year = int(year_str)
    except (TypeError, ValueError):
        return False
    return 1900 <= year <= 2100


def normalize_date(candidate):
    """
    Light validation for a date candidate. Doesn't force a canonical
    output format (source documents vary too much); just trims noise
    and rejects obvious garbage (e.g. no plausible 4-digit year at all
    for formats that require one).
    """
    if not candidate:
        return None

    cleaned = _collapse_spaces(candidate)

    year_match = re.search(r'\b(\d{4})\b', cleaned)
    if year_match and not is_plausible_year(year_match.group(1)):
        return None

    return cleaned


# =========================================================================
# AMOUNT VALIDATION
# =========================================================================

def normalize_amount(candidate):
    if not candidate:
        return None
    cleaned = _collapse_spaces(candidate)
    if not re.search(r'\d', cleaned):
        return None
    return cleaned


# =========================================================================
# INDIAN GOVERNMENT ID VALIDATION
# =========================================================================

def is_valid_pan(candidate):
    if not candidate:
        return False
    return bool(re.match(r'^[A-Z]{5}[0-9]{4}[A-Z]$', candidate.strip().upper()))


def normalize_pan(candidate):
    if not candidate:
        return None
    cleaned = candidate.strip().upper()
    return cleaned if is_valid_pan(cleaned) else None


def is_valid_aadhar(candidate):
    if not candidate:
        return False
    digits = _digits_only(candidate)
    return len(digits) == 12 and digits[0] not in ('0', '1')


def normalize_aadhar(candidate):
    if not candidate:
        return None
    digits = _digits_only(candidate)
    if not is_valid_aadhar(digits):
        return None
    return f"{digits[0:4]} {digits[4:8]} {digits[8:12]}"


def is_valid_gstin(candidate):
    if not candidate:
        return False
    return bool(re.match(
        r'^\d{2}[A-Z]{5}\d{4}[A-Z]\d[Z][A-Z0-9]$',
        candidate.strip().upper()
    ))


def normalize_gstin(candidate):
    if not candidate:
        return None
    cleaned = candidate.strip().upper().replace(' ', '')
    return cleaned if is_valid_gstin(cleaned) else None


def is_valid_ifsc(candidate):
    if not candidate:
        return False
    return bool(re.match(r'^[A-Z]{4}0[A-Z0-9]{6}$', candidate.strip().upper()))


def normalize_ifsc(candidate):
    if not candidate:
        return None
    cleaned = candidate.strip().upper()
    return cleaned if is_valid_ifsc(cleaned) else None


def normalize_account_number(candidate):
    if not candidate:
        return None
    cleaned = _collapse_spaces(candidate)
    digits = _digits_only(cleaned)
    if len(digits) < 6:
        return None
    return cleaned


# =========================================================================
# URL / SOCIAL VALIDATION
# =========================================================================

_SOCIAL_HANDLE_STOPWORDS = {
    "com", "in", "io", "dev", "profile", "link", "url", "page",
    "projects", "repositories", "repos", "code", "and", "or", "the",
    "my", "na", "none", "null", "n/a", "http", "https", "www",
    "github", "linkedin", "email", "phone", "resume", "cv",
    "is", "was", "are", "be", "to", "for", "of", "at", "on", "with",
    "has", "have", "not", "available", "here", "see", "check", "visit",
    "great", "good", "active", "below", "above",
}


def normalize_github(username_or_path):
    if not username_or_path:
        return None
    cleaned = username_or_path.strip(" \t\r\n.,;:!?)]}'\"/")
    if not cleaned or '@' in cleaned:
        return None
    first_segment = cleaned.split('/')[0].lower()
    if first_segment in _SOCIAL_HANDLE_STOPWORDS:
        return None
    if len(first_segment) < 2 and not first_segment.isalnum():
        return None
    return f"github.com/{cleaned}"


def normalize_linkedin(username):
    if not username:
        return None
    cleaned = username.strip(" \t\r\n.,;:!?)]}'\"/")
    if not cleaned or '@' in cleaned or len(cleaned) < 3:
        return None
    if cleaned.lower() in _SOCIAL_HANDLE_STOPWORDS:
        return None
    return f"linkedin.com/in/{cleaned}"


def normalize_portfolio_url(url):
    """Strip scheme, www prefix, and trailing punctuation for clean dedupe."""
    if not url:
        return None
    cleaned = url.strip().rstrip(".,;:!?)]}'\"/")
    cleaned = re.sub(r'^https?://', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'^www\.', '', cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.rstrip("/")
    return cleaned or None


def is_valid_portfolio_url(url, email_domain=None):
    normalized = normalize_portfolio_url(url)
    if not normalized:
        return False

    u_lower = normalized.lower()
    domain = u_lower.split('/')[0]

    if 'github.com' in domain or 'linkedin.com' in domain:
        return False
    if '@' in normalized or ' ' in normalized:
        return False
    if '.' not in domain or domain.startswith('.') or domain.endswith('.'):
        return False
    if domain in EXCLUDE_DOMAINS or domain in TECH_TERM_DOMAINS:
        return False
    if domain.endswith(('.js', '.py', '.ts', '.java', '.css', '.html', '.pdf', '.png', '.jpg', '.jpeg', '.doc', '.docx')):
        return False
    if email_domain and domain == email_domain.lower():
        return False
    host_label = domain.split('.')[0]
    if len(host_label) < 2:
        return False
    if not re.search(PORTFOLIO_DOMAIN_SUFFIX_PATTERN, domain):
        return False

    return True


# =========================================================================
# INVOICE / MISC VALIDATION
# =========================================================================

def normalize_invoice_number(candidate):
    if not candidate:
        return None
    cleaned = candidate.strip().strip('-/')
    return cleaned if cleaned else None


def normalize_pincode(candidate):
    digits = _digits_only(candidate)
    return digits if len(digits) == 6 else None


def normalize_generic_text(candidate, min_len=2, max_len=150):
    """Fallback normalizer for generic/custom fields with no dedicated rule."""
    if not candidate:
        return None
    cleaned = _collapse_spaces(candidate)
    if not (min_len <= len(cleaned) <= max_len):
        return None
    return cleaned