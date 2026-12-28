"""
backend/excel_exporter.py

Strict, formula-injection-safe Excel (.xlsx) workbook generator using
OpenPyXL. Streams entirely in memory (BytesIO) with professional warm
editorial formatting matching the web UI.
"""

from datetime import datetime
from io import BytesIO
import re
from typing import Any, Dict, List, Tuple

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from backend.config import get_config
from backend.document_analyzer import sanitize_sheet_name


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_SIGNED_NUMBER_RE = re.compile(r"^-?\d{1,3}(?:,\d{3})*(?:\.\d+)?$|^-?\d+(?:\.\d+)?$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TEXT_COLUMN_HINTS = (
    "phone", "mobile", "contact", "tel", "cell",
    "account", "invoice", "bill no", "receipt no",
    "pan", "gst", "gstin", "aadhar", "aadhaar", "ifsc",
    "pin", "zip", "postal", "roll", "reg", "id", "code", "number", "no",
)
_CURRENCY_RE = re.compile(r"^(?:₹|Rs\.?|INR|\$|€|£)?\s*(-?\d{1,3}(?:,\d{3})*(?:\.\d{1,2})|-?\d+\.\d{1,2})$", re.IGNORECASE)
_INT_RE = re.compile(r"^-?\d{1,9}$")

# Warm editorial palette matching static/css/style.css
_HEADER_FILL = PatternFill("solid", fgColor="3D2B1F")
_HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
_ZEBRA_FILL = PatternFill("solid", fgColor="FAF8F4")
_WHITE_FILL = PatternFill("solid", fgColor="FFFFFF")
_UNCERTAIN_FILL = PatternFill("solid", fgColor="FFF3DC")
_MISSING_FILL = PatternFill("solid", fgColor="F2ECE3")
_BODY_FONT = Font(name="Calibri", size=10, color="1A1410")
_MISSING_FONT = Font(name="Calibri", size=10, italic=True, color="8A7968")
_THIN_SIDE = Side(style="thin", color="D8CCB8")
_CELL_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)


def sanitize_download_filename(raw_name: Any) -> str:
    base = str(raw_name or "extracted_document").strip()
    base = re.sub(r"[\r\n\"\\/]+", "_", base)
    base = re.sub(r"\.(?:xlsx|pdf|png|jpe?g|tiff?|bmp)$", "", base, flags=re.IGNORECASE)
    base = re.sub(r"\.{2,}", "_", base)
    base = re.sub(r"[^A-Za-z0-9._\- ]+", "_", base)
    base = re.sub(r"_+", "_", base).strip(" ._")
    if not base:
        base = "extracted_document"
    return f"{base[:80]}.xlsx"


def validate_export_payload(payload: Any) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Strictly validate user-edited spreadsheet export JSON.
    Raises ValueError with a safe message on any violation.
    """
    if not isinstance(payload, dict):
        raise ValueError("Export payload must be a JSON object.")

    cfg = get_config()
    raw_sheets = payload.get("sheets")
    if not isinstance(raw_sheets, list) or not raw_sheets:
        raise ValueError("Export payload must include at least one sheet.")
    if len(raw_sheets) > cfg.MAX_EXPORT_SHEETS:
        raise ValueError(f"Too many sheets. Maximum allowed is {cfg.MAX_EXPORT_SHEETS}.")

    validated: List[Dict[str, Any]] = []
    existing_names: set = set()

    for idx, sheet in enumerate(raw_sheets):
        if not isinstance(sheet, dict):
            raise ValueError(f"Sheet {idx + 1} must be an object.")

        columns = sheet.get("columns")
        rows = sheet.get("rows")
        if not isinstance(columns, list) or not columns:
            raise ValueError(f"Sheet {idx + 1} must include at least one column.")
        if len(columns) > cfg.MAX_EXPORT_COLS:
            raise ValueError(f"Sheet {idx + 1} exceeds maximum of {cfg.MAX_EXPORT_COLS} columns.")
        if not isinstance(rows, list):
            raise ValueError(f"Sheet {idx + 1} rows must be a list.")
        if len(rows) > cfg.MAX_EXPORT_ROWS:
            raise ValueError(f"Sheet {idx + 1} exceeds maximum of {cfg.MAX_EXPORT_ROWS} rows.")

        clean_cols: List[str] = []
        for c_idx, col in enumerate(columns):
            if col is None:
                clean_cols.append(f"Column {c_idx + 1}")
                continue
            col_str = str(col).strip()
            if len(col_str) > 120:
                raise ValueError(f"Column header too long in sheet {idx + 1}.")
            clean_cols.append(col_str or f"Column {c_idx + 1}")

        col_count = len(clean_cols)
        clean_rows: List[List[Any]] = []
        for r_idx, row in enumerate(rows):
            if not isinstance(row, list):
                raise ValueError(f"Row {r_idx + 1} in sheet {idx + 1} must be a list.")
            if len(row) > col_count:
                raise ValueError(f"Row {r_idx + 1} in sheet {idx + 1} has more cells than columns.")
            clean_row: List[Any] = []
            for cell in row:
                if cell is None:
                    clean_row.append("")
                elif isinstance(cell, (bool, int, float)):
                    clean_row.append(cell)
                elif isinstance(cell, str):
                    if len(cell) > cfg.MAX_EXPORT_CELL_LENGTH:
                        raise ValueError(f"Cell value exceeds {cfg.MAX_EXPORT_CELL_LENGTH} characters.")
                    clean_row.append(cell)
                else:
                    raise ValueError(f"Unsupported cell value type in sheet {idx + 1}, row {r_idx + 1}.")
            if len(clean_row) < col_count:
                clean_row.extend([""] * (col_count - len(clean_row)))
            clean_rows.append(clean_row)

        cell_flags = sheet.get("cell_flags") if isinstance(sheet.get("cell_flags"), dict) else {}
        validated.append({
            "name": sanitize_sheet_name(sheet.get("name") or f"Sheet {idx + 1}", existing_names),
            "columns": clean_cols,
            "rows": clean_rows,
            "cell_flags": cell_flags,
        })

    filename = sanitize_download_filename(payload.get("filename") or payload.get("title") or "extracted_document")
    return filename, validated


def _is_text_column(header: str) -> bool:
    lowered = (header or "").lower()
    return any(hint in lowered for hint in _TEXT_COLUMN_HINTS)


def _escape_formula_if_needed(text: str) -> str:
    """Prefix leading formula triggers with a single quote to prevent formula injection."""
    if text and text[0] in _FORMULA_PREFIXES:
        return f"'{text}"
    return text


def _write_safe_cell(cell, raw_value: Any, column_header: str, is_header: bool = False) -> str:
    """Write cell value with safe typing and formula-injection protection. Returns display text."""
    if is_header:
        text = _escape_formula_if_needed(str(raw_value))
        cell.value = text
        cell.data_type = "s"
        return text

    if isinstance(raw_value, bool):
        text = "Yes" if raw_value else "No"
        cell.value = text
        cell.data_type = "s"
        return text

    if isinstance(raw_value, (int, float)):
        cell.value = raw_value
        cell.number_format = "#,##0.00" if isinstance(raw_value, float) else "0"
        return str(raw_value)

    text = str(raw_value or "")
    stripped = text.strip()
    if stripped == "":
        cell.value = ""
        cell.data_type = "s"
        return ""

    # Preserve identifier/phone/account columns as text (keeps leading zeros, avoids 9.17E+09)
    text_col = _is_text_column(column_header)
    if not text_col:
        # Pure ISO date -> native Excel date
        if _ISO_DATE_RE.match(stripped):
            try:
                cell.value = datetime.strptime(stripped, "%Y-%m-%d").date()
                cell.number_format = "yyyy-mm-dd"
                return stripped
            except ValueError:
                pass

        # Signed decimal / currency -> numeric float
        if _SIGNED_NUMBER_RE.match(stripped):
            num_clean = stripped.replace(",", "")
            if "." in num_clean:
                cell.value = float(num_clean)
                cell.number_format = "#,##0.00"
                return stripped
            if _INT_RE.match(num_clean) and not (len(num_clean) > 1 and num_clean.startswith("0")):
                cell.value = int(num_clean)
                cell.number_format = "0"
                return stripped

        curr_match = _CURRENCY_RE.match(stripped)
        if curr_match:
            try:
                cell.value = float(curr_match.group(1).replace(",", ""))
                cell.number_format = "#,##0.00"
                return stripped
            except ValueError:
                pass

    safe_text = _escape_formula_if_needed(text)
    cell.value = safe_text
    cell.data_type = "s"
    cell.number_format = "@"
    return safe_text


def build_excel_workbook(payload: Any) -> Tuple[BytesIO, str]:
    """
    Validate payload and return (xlsx_bytes_io, safe_filename).
    Raises ValueError if payload fails validation.
    """
    filename, sheets = validate_export_payload(payload)

    wb = Workbook()
    # Remove default blank sheet; we'll add validated sheets cleanly
    wb.remove(wb.active)

    for sheet_data in sheets:
        ws = wb.create_sheet(title=sheet_data["name"])
        columns = sheet_data["columns"]
        rows = sheet_data["rows"]
        cell_flags = sheet_data["cell_flags"]

        max_widths = [max(12, len(c) + 4) for c in columns]

        # Header row
        for c_idx, col_name in enumerate(columns, start=1):
            cell = ws.cell(row=1, column=c_idx)
            _write_safe_cell(cell, col_name, col_name, is_header=True)
            cell.fill = _HEADER_FILL
            cell.font = _HEADER_FONT
            cell.border = _CELL_BORDER
            cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        ws.row_dimensions[1].height = 26

        # Data rows
        for r_idx, row_vals in enumerate(rows):
            excel_row = r_idx + 2
            zebra_fill = _ZEBRA_FILL if r_idx % 2 == 1 else _WHITE_FILL
            for c_idx, val in enumerate(row_vals):
                cell = ws.cell(row=excel_row, column=c_idx + 1)
                display = _write_safe_cell(cell, val, columns[c_idx], is_header=False)
                cell.border = _CELL_BORDER
                cell.alignment = Alignment(vertical="top", wrap_text=True)

                flag = cell_flags.get(f"{r_idx}:{c_idx}")
                flag_status = flag.get("status") if isinstance(flag, dict) else None
                if flag_status == "uncertain":
                    cell.fill = _UNCERTAIN_FILL
                    cell.font = _BODY_FONT
                elif flag_status == "missing" or display == "":
                    cell.fill = _MISSING_FILL
                    cell.font = _MISSING_FONT
                else:
                    cell.fill = zebra_fill
                    cell.font = _BODY_FONT

                # Adjust column width estimate (clamped 12..50)
                first_line = display.split("\n")[0] if display else ""
                max_widths[c_idx] = min(50, max(max_widths[c_idx], len(first_line) + 3))

        for c_idx, width in enumerate(max_widths, start=1):
            ws.column_dimensions[get_column_letter(c_idx)].width = width

        # Estimate comfortable row heights for wrapped multi-line content
        # while preserving complete cell values (never truncating text).
        for r_idx, row_vals in enumerate(rows):
            excel_row = r_idx + 2
            max_lines = 1
            for c_idx, val in enumerate(row_vals):
                text = "" if val is None else str(val)
                if not text:
                    continue
                col_width = max(12, max_widths[c_idx])
                line_count = 0
                for part in text.split("\n"):
                    line_count += max(1, (len(part) + int(col_width) - 1) // int(col_width))
                if line_count > max_lines:
                    max_lines = line_count
            ws.row_dimensions[excel_row].height = min(240, max(20, max_lines * 15 + 6))

        ws.freeze_panes = "A2"
        last_col = get_column_letter(len(columns))
        last_row = max(1, len(rows) + 1)
        ws.auto_filter.ref = f"A1:{last_col}{last_row}"

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return output, filename
