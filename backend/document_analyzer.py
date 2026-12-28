"""
backend/document_analyzer.py

Intelligent document structuring layer using the Gemini REST API via
Python's standard library urllib.request (zero extra dependencies), with
automatic deterministic fallback to the existing rule-based parser.

Strict guarantees:
  - Never invent missing information.
  - Always preserve the original raw OCR text unmodified.
  - Never expose GEMINI_API_KEY in logs, tracebacks, or API responses.
  - Gemini failure/timeout/absence never breaks document extraction.
"""

import json
import logging
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from backend.config import get_config


logger = logging.getLogger(__name__)

VALID_DOCUMENT_TYPES = {
    "invoice",
    "receipt",
    "resume",
    "bank_statement",
    "marksheet",
    "general",
}

_ALLOWED_CELL_STATUSES = {"verified", "missing", "uncertain"}
_STRICT_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

_INVALID_SHEET_CHARS_RE = re.compile(r"[\[\]:*?/\\]")

_SYSTEM_PROMPT = """You are a strict document-to-spreadsheet structuring engine.
Convert the provided OCR text (and deterministic hint fields) into structured JSON suitable for an Excel workbook.

Rules:
1. Return ONLY valid JSON matching the schema below — no markdown fences, no commentary.
2. NEVER invent, guess, or fabricate values that are not present in the OCR text.
3. If a standard field is absent or unreadable, leave the cell value as "" and add a cell_flag with status "missing" and a short reason.
4. If an OCR value appears garbled, incomplete, or ambiguous, preserve the value and add a cell_flag with status "uncertain" and a short reason.
5. Choose the single best document_type from: invoice, receipt, resume, bank_statement, marksheet, general.
6. Choose clear, natural Excel column headers and split into multiple sheets when appropriate:
   - invoice / receipt: "Summary" + "Line Items" (if line items exist)
   - resume: "Profile", "Skills", "Experience", "Education", "Projects" (only non-empty sections)
   - bank_statement: "Account Summary" + "Transactions"
   - marksheet: "Student Info" + "Subjects & Marks"
   - general: "Extracted Data"
7. Preserve original numbers, dates, currencies, phone numbers, and IDs faithfully.
8. For every sheet, every row in "rows" MUST have the exact same length as "columns".
9. Use cell_flags keys as "<row_index>:<col_index>" (0-based indices into "rows").

Schema:
{
  "document_type": "invoice | receipt | resume | bank_statement | marksheet | general",
  "title": "Short descriptive document title",
  "warnings": ["Optional concise data-quality warnings"],
  "sheets": [
    {
      "name": "Sheet Name (max 31 chars)",
      "columns": ["Col 1", "Col 2"],
      "rows": [["val1", "val2"]],
      "cell_flags": {
        "0:1": {"status": "uncertain", "reason": "Short reason"}
      }
    }
  ]
}"""


def sanitize_sheet_name(name: str, existing_lower: set, fallback: str = "Sheet") -> str:
    cleaned = _INVALID_SHEET_CHARS_RE.sub(" ", str(name or "")).strip(" '\"")
    cleaned = re.sub(r"\s+", " ", cleaned) or fallback
    cleaned = cleaned[:31]

    candidate = cleaned
    counter = 2
    while candidate.lower() in existing_lower:
        suffix = f" ({counter})"
        candidate = f"{cleaned[:31 - len(suffix)]}{suffix}"
        counter += 1
    existing_lower.add(candidate.lower())
    return candidate


def _stringify_cell(value: Any, max_len: int) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return str(value)[:max_len]
    if isinstance(value, list):
        items = [_stringify_cell(v, max_len) for v in value]
        return ", ".join(i for i in items if i)[:max_len]
    if isinstance(value, dict):
        parts = [f"{k}: {_stringify_cell(v, max_len)}" for k, v in value.items() if v not in (None, "", [])]
        return "; ".join(parts)[:max_len]
    return str(value).strip()[:max_len]


def _humanize_key(key: str) -> str:
    return re.sub(r"\s+", " ", str(key).replace("_", " ").replace("-", " ")).strip().title()


def _strip_json_fences(text: str) -> str:
    stripped = (text or "").strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.IGNORECASE)
        stripped = re.sub(r"\s*```$", "", stripped)
    return stripped.strip()


def _flag_email_uncertainty(
    columns: List[str],
    rows: List[List[str]],
    cell_flags: Dict[str, Dict[str, str]],
    raw_text: str,
) -> None:
    """
    Flag malformed or OCR-inferred email addresses as 'uncertain' so users
    always review them before exporting.
    """
    raw_lower = (raw_text or "").lower()
    col_lower = [c.strip().lower() for c in columns]

    # Identify email columns in tabular sheets (e.g. Resume Profile table)
    email_col_indices = {idx for idx, c in enumerate(col_lower) if "email" in c or c == "e-mail"}
    is_kv_sheet = len(col_lower) >= 2 and col_lower[0] == "field" and col_lower[1] == "value"

    def _check_email_cell(r_idx: int, c_idx: int, val: str) -> None:
        cleaned = val.strip()
        if not cleaned:
            return
        key = f"{r_idx}:{c_idx}"
        if key in cell_flags:
            return
        if not _STRICT_EMAIL_RE.match(cleaned):
            cell_flags[key] = {
                "status": "uncertain",
                "reason": "OCR email looks incomplete or malformed — please verify against original text.",
            }
        elif cleaned.lower() not in raw_lower:
            cell_flags[key] = {
                "status": "uncertain",
                "reason": "Email was normalized/inferred from OCR text — please verify against original text.",
            }

    for r_idx, row in enumerate(rows):
        for c_idx in email_col_indices:
            if c_idx < len(row):
                _check_email_cell(r_idx, c_idx, row[c_idx])
        if is_kv_sheet and row and "email" in row[0].strip().lower() and len(row) > 1:
            _check_email_cell(r_idx, 1, row[1])


def _normalize_sheet(
    raw_sheet: Any,
    existing_lower: set,
    max_rows: int,
    max_cols: int,
    max_cell_len: int,
    raw_text: str = "",
) -> Optional[Dict[str, Any]]:
    if not isinstance(raw_sheet, dict):
        return None

    raw_cols = raw_sheet.get("columns")
    raw_rows = raw_sheet.get("rows")
    if not isinstance(raw_cols, list) or not isinstance(raw_rows, list):
        return None

    columns = [_stringify_cell(c, 120) or f"Column {idx + 1}" for idx, c in enumerate(raw_cols[:max_cols])]
    if not columns:
        return None

    col_count = len(columns)
    rows: List[List[str]] = []
    for raw_row in raw_rows[:max_rows]:
        if not isinstance(raw_row, list):
            continue
        row = [_stringify_cell(cell, max_cell_len) for cell in raw_row[:col_count]]
        if len(row) < col_count:
            row.extend([""] * (col_count - len(row)))
        rows.append(row)

    cell_flags: Dict[str, Dict[str, str]] = {}
    raw_flags = raw_sheet.get("cell_flags")
    if isinstance(raw_flags, dict):
        for coord, flag in raw_flags.items():
            if not isinstance(coord, str) or not isinstance(flag, dict):
                continue
            m = re.fullmatch(r"(\d+):(\d+)", coord.strip())
            if not m:
                continue
            r_idx, c_idx = int(m.group(1)), int(m.group(2))
            if r_idx >= len(rows) or c_idx >= col_count:
                continue
            status = str(flag.get("status", "")).strip().lower()
            if status not in _ALLOWED_CELL_STATUSES or status == "verified":
                continue
            reason = _stringify_cell(flag.get("reason", ""), 200)
            cell_flags[f"{r_idx}:{c_idx}"] = {"status": status, "reason": reason}

    # Mark empty Note column in verified key-value rows as intentionally blank
    # rather than flagging it as a missing extracted value.
    col_lower = [c.strip().lower() for c in columns]
    note_col_idx = col_lower.index("note") if "note" in col_lower else -1

    # Ensure blank data cells are surfaced as missing if not already flagged
    for r_idx, row in enumerate(rows):
        for c_idx, cell in enumerate(row):
            if c_idx == note_col_idx:
                continue
            key = f"{r_idx}:{c_idx}"
            if cell == "" and key not in cell_flags:
                cell_flags[key] = {"status": "missing", "reason": "Not found in document"}

    # Deterministically flag malformed or OCR-inferred email values
    _flag_email_uncertainty(columns, rows, cell_flags, raw_text)

    return {
        "name": sanitize_sheet_name(raw_sheet.get("name") or "Sheet", existing_lower),
        "columns": columns,
        "rows": rows,
        "cell_flags": cell_flags,
    }


def normalize_analysis(
    raw_analysis: Dict[str, Any],
    raw_text: str,
    source: str,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate and normalize any analyzer output into the canonical schema."""
    cfg = get_config()
    doc_type = str(raw_analysis.get("document_type", "general")).strip().lower()
    if doc_type not in VALID_DOCUMENT_TYPES:
        doc_type = "general"

    title = _stringify_cell(raw_analysis.get("title") or _humanize_key(doc_type), 120) or "Extracted Document"

    warnings_list: List[str] = []
    raw_warnings = raw_analysis.get("warnings")
    if isinstance(raw_warnings, list):
        for w in raw_warnings[:20]:
            text = _stringify_cell(w, 300)
            if text and text not in warnings_list:
                warnings_list.append(text)

    existing_lower: set = set()
    sheets: List[Dict[str, Any]] = []
    raw_sheets = raw_analysis.get("sheets")
    if isinstance(raw_sheets, list):
        for s in raw_sheets[:cfg.MAX_EXPORT_SHEETS]:
            normalized = _normalize_sheet(
                s,
                existing_lower,
                max_rows=cfg.MAX_EXPORT_ROWS,
                max_cols=cfg.MAX_EXPORT_COLS,
                max_cell_len=cfg.MAX_EXPORT_CELL_LENGTH,
                raw_text=raw_text,
            )
            if normalized:
                sheets.append(normalized)

    if not sheets:
        raise ValueError("Analyzer returned no valid sheets.")

    return {
        "document_type": doc_type,
        "title": title,
        "source": source,
        "model": model,
        "warnings": warnings_list,
        "sheets": sheets,
        "raw_text": raw_text,
    }


def _detect_fallback_doc_type(raw_text: str, parsed_data: Dict[str, Any]) -> str:
    if parsed_data.get("document_type") == "resume":
        return "resume"
    lowered = (raw_text or "").lower()
    if any(k in lowered for k in ("marksheet", "mark sheet", "grade sheet", "transcript", "cgpa", "sgpa", "roll no")):
        return "marksheet"
    if any(k in lowered for k in ("bank statement", "account statement", "opening balance", "closing balance", "ifsc")):
        return "bank_statement"
    if any(k in lowered for k in ("invoice no", "invoice #", "tax invoice", "gstin", "bill to")):
        return "invoice"
    if any(k in lowered for k in ("receipt", "cash memo", "payment received", "thank you for shopping")):
        return "receipt"
    return "general"


def build_rule_based_analysis(
    raw_text: str,
    parsed_data: Dict[str, Any],
    requested_fields: Optional[List[str]] = None,
    fallback_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Build canonical spreadsheet analysis deterministically without AI."""
    warnings_list: List[str] = []
    if fallback_reason:
        warnings_list.append(fallback_reason)

    if requested_fields:
        rows = []
        cell_flags: Dict[str, Dict[str, str]] = {}
        for idx, (k, v) in enumerate(parsed_data.items()):
            if k in ("raw_text", "document_type", "resume_sections"):
                continue
            val_str = _stringify_cell(v, get_config().MAX_EXPORT_CELL_LENGTH)
            status = "verified" if val_str else "missing"
            rows.append([_humanize_key(k), val_str, status, "" if val_str else "Not found in OCR text"])
            if not val_str:
                cell_flags[f"{idx}:1"] = {"status": "missing", "reason": "Not found in OCR text"}

        if not rows:
            rows = [["Info", "", "missing", "No requested fields extracted"]]
            cell_flags["0:1"] = {"status": "missing", "reason": "No requested fields extracted"}

        return normalize_analysis(
            {
                "document_type": "general",
                "title": "Requested Fields",
                "warnings": warnings_list,
                "sheets": [{
                    "name": "Extracted Fields",
                    "columns": ["Field", "Value", "Status", "Note"],
                    "rows": rows,
                    "cell_flags": cell_flags,
                }],
            },
            raw_text=raw_text,
            source="rule_based_fallback",
            model=None,
        )

    doc_type = _detect_fallback_doc_type(raw_text, parsed_data)
    sheets: List[Dict[str, Any]] = []

    if doc_type == "resume":
        profile_fields = [
            ("Name", parsed_data.get("names")),
            ("Email", parsed_data.get("email")),
            ("Phone", parsed_data.get("phones")),
            ("GitHub", parsed_data.get("github")),
            ("LinkedIn", parsed_data.get("linkedin")),
            ("Portfolio", parsed_data.get("portfolio")),
            ("Dates", parsed_data.get("dates")),
        ]
        profile_rows = []
        profile_flags: Dict[str, Dict[str, str]] = {}
        for idx, (label, val) in enumerate(profile_fields):
            val_str = _stringify_cell(val, get_config().MAX_EXPORT_CELL_LENGTH)
            status = "verified" if val_str else "missing"
            profile_rows.append([label, val_str, status, "" if val_str else "Not found in OCR text"])
            if not val_str:
                profile_flags[f"{idx}:1"] = {"status": "missing", "reason": "Not found in OCR text"}

        sheets.append({
            "name": "Profile",
            "columns": ["Field", "Value", "Status", "Note"],
            "rows": profile_rows,
            "cell_flags": profile_flags,
        })

        sections = parsed_data.get("resume_sections") or {}
        if isinstance(sections, dict):
            skills = sections.get("skills")
            if isinstance(skills, list) and skills:
                sheets.append({
                    "name": "Skills",
                    "columns": ["Skill"],
                    "rows": [[s] for s in skills],
                    "cell_flags": {},
                })

            for sec_name, sheet_title in (
                ("experience", "Experience"),
                ("internships", "Internships"),
                ("education", "Education"),
                ("projects", "Projects"),
                ("certifications", "Certifications"),
                ("achievements", "Achievements"),
                ("leadership", "Leadership"),
                ("summary", "Summary"),
            ):
                content = sections.get(sec_name)
                if not content:
                    continue
                dates_val = _stringify_cell(sections.get(f"{sec_name}_dates", []), 500)
                if sec_name in ("experience", "internships", "education"):
                    sheets.append({
                        "name": sheet_title,
                        "columns": ["Details", "Dates"],
                        "rows": [[_stringify_cell(content, get_config().MAX_EXPORT_CELL_LENGTH), dates_val]],
                        "cell_flags": {},
                    })
                else:
                    sheets.append({
                        "name": sheet_title,
                        "columns": ["Details"],
                        "rows": [[_stringify_cell(content, get_config().MAX_EXPORT_CELL_LENGTH)]],
                        "cell_flags": {},
                    })
    else:
        ordered_keys = ["names", "email", "phones", "dates", "amounts", "github", "linkedin", "portfolio"]
        rows = []
        cell_flags = {}
        for k in ordered_keys:
            if k not in parsed_data:
                continue
            val_str = _stringify_cell(parsed_data.get(k), get_config().MAX_EXPORT_CELL_LENGTH)
            idx = len(rows)
            status = "verified" if val_str else "missing"
            rows.append([_humanize_key(k), val_str, status, "" if val_str else "Not found in OCR text"])
            if not val_str:
                cell_flags[f"{idx}:1"] = {"status": "missing", "reason": "Not found in OCR text"}

        sheets.append({
            "name": "Summary" if doc_type in ("invoice", "receipt", "bank_statement", "marksheet") else "Extracted Data",
            "columns": ["Field", "Value", "Status", "Note"],
            "rows": rows,
            "cell_flags": cell_flags,
        })

    return normalize_analysis(
        {
            "document_type": doc_type,
            "title": f"{_humanize_key(doc_type)} Data",
            "warnings": warnings_list,
            "sheets": sheets,
        },
        raw_text=raw_text,
        source="rule_based_fallback",
        model=None,
    )


class DocumentAnalyzer:
    """Calls Gemini REST API via urllib.request with safe deterministic fallback."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[int] = None,
        enabled: Optional[bool] = None,
    ):
        cfg = get_config()
        self.api_key = cfg.GEMINI_API_KEY if api_key is None else api_key.strip()
        self.model = (cfg.GEMINI_MODEL if model is None else model.strip()) or "gemini-3.5-flash-lite"
        self.timeout = cfg.GEMINI_TIMEOUT if timeout is None else timeout
        self.enabled = (cfg.USE_GEMINI if enabled is None else enabled) and bool(self.api_key)

    def _call_gemini_rest(self, raw_text: str, parsed_hints: Dict[str, Any]) -> Dict[str, Any]:
        # Pass API key via header (never URL query string) so it cannot leak into URL logs.
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        hints_copy = {k: v for k, v in parsed_hints.items() if k != "raw_text"}

        user_prompt = (
            "Structure this OCR output into the required JSON spreadsheet schema.\n\n"
            f"OCR_TEXT:\n{raw_text[:18000]}\n\n"
            f"RULE_BASED_HINTS (reference only; verify against OCR_TEXT):\n"
            f"{json.dumps(hints_copy, ensure_ascii=False)[:6000]}"
        )

        body = {
            "system_instruction": {"parts": [{"text": _SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }

        req = urllib.request.Request(
            endpoint,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            },
            method="POST",
        )

        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            response_body = json.loads(resp.read().decode("utf-8"))

        candidates = response_body.get("candidates") or []
        if not candidates:
            raise ValueError("Gemini response contained no candidates.")
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        if not parts or "text" not in parts[0]:
            raise ValueError("Gemini response contained no text output.")

        parsed_json = json.loads(_strip_json_fences(parts[0]["text"]))
        if not isinstance(parsed_json, dict):
            raise ValueError("Gemini JSON output must be an object.")
        return parsed_json

    def analyze(
        self,
        raw_text: str,
        parsed_data: Dict[str, Any],
        requested_fields: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Return normalized multi-sheet spreadsheet analysis.

        When requested_fields are supplied, preserves exact deterministic
        field selection without unnecessary LLM calls.
        When Gemini is unconfigured, disabled, times out, or errors,
        gracefully falls back to rule-based structuring.
        """
        if requested_fields:
            return build_rule_based_analysis(raw_text, parsed_data, requested_fields=requested_fields)

        if not self.enabled:
            return build_rule_based_analysis(
                raw_text,
                parsed_data,
                fallback_reason="Gemini AI is not configured; showing rule-based structured extraction.",
            )

        try:
            gemini_json = self._call_gemini_rest(raw_text, parsed_data)
            return normalize_analysis(
                gemini_json,
                raw_text=raw_text,
                source="gemini",
                model=self.model,
            )
        except urllib.error.HTTPError as exc:
            logger.warning("Gemini API HTTP error (status=%s); falling back to rule-based parsing.", exc.code)
            return build_rule_based_analysis(
                raw_text,
                parsed_data,
                fallback_reason=f"AI structuring unavailable (HTTP {exc.code}); showing rule-based extraction.",
            )
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.warning("Gemini API request failed (%s); falling back to rule-based parsing.", type(exc).__name__)
            return build_rule_based_analysis(
                raw_text,
                parsed_data,
                fallback_reason="AI structuring timed out or was unreachable; showing rule-based extraction.",
            )
        except Exception as exc:
            logger.warning("Gemini output could not be processed (%s); falling back to rule-based parsing.", type(exc).__name__)
            return build_rule_based_analysis(
                raw_text,
                parsed_data,
                fallback_reason="AI structuring returned an invalid response; showing rule-based extraction.",
            )
