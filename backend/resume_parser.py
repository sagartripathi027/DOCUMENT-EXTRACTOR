"""
backend/resume_parser.py

Conservative resume detection and section-aware parsing.

Only activates resume-specific section extraction when the document
shows clear structural evidence of being a resume (multiple standard
resume section headings). Never assumes every document is a resume.
"""

import re
from typing import Dict, List, Tuple

from backend import patterns as pat


RESUME_SECTION_PATTERNS: List[Tuple[str, str]] = [
    ("contact", r"contact\s+information|personal\s+details|contact\s+details|contact"),
    ("summary", r"professional\s+summary|career\s+objective|executive\s+summary|summary|objective|about\s+me|profile"),
    ("skills", r"technical\s+skills|key\s+skills|core\s+competencies|skills\s*(?:&|and)\s*tools|tech\s+stack|technologies|skills"),
    ("internships", r"internships?|industrial\s+training"),
    ("experience", r"work\s+experience|professional\s+experience|employment\s+history|relevant\s+experience|experience"),
    ("projects", r"academic\s+projects|personal\s+projects|key\s+projects|selected\s+projects|projects"),
    ("education", r"academic\s+background|educational\s+qualifications?|qualifications?|education"),
    ("certifications", r"certifications?|certificates?|licenses?\s*(?:&|and)\s*certifications?|courses"),
    ("achievements", r"achievements?|awards?\s*(?:&|and)\s*honors?|honors?\s*(?:&|and)\s*awards?|accomplishments?|awards?"),
    ("leadership", r"leadership\s*(?:&|and)\s*activities|positions?\s+of\s+responsibility|extracurricular(?:\s+activities)?|activities|volunteer(?:ing)?|leadership"),
]

# Core headings that strongly indicate a resume (as opposed to generic words
# like "profile" or "contact" that also appear on invoices/letters).
_STRONG_RESUME_SECTIONS = {
    "summary", "skills", "experience", "internships",
    "projects", "education", "certifications", "achievements", "leadership",
}

_COMBINED_HEADING_RE = re.compile(
    r"(?im)(?:^|(?<=\s)|(?<=[\|]))(?:"
    + "|".join(f"(?P<{name}>{expr})" for name, expr in RESUME_SECTION_PATTERNS)
    + r")(?:\s*[:\-]?\s*)(?=$|\n|\s{1,})"
)

_ENTRY_DATE_RE = re.compile(
    rf"(?:\b(?:{pat.MONTHS})[a-zA-Z]*\.?\s+\d{{4}}\s*[-–—to]+\s*(?:(?:{pat.MONTHS})[a-zA-Z]*\.?\s+\d{{4}}|present|current|now)"
    r"|\b(?:19|20)\d{2}\s*[-–—/]\s*(?:(?:19|20)\d{2}|present|current|now)\b"
    r"|\b(?:19|20)\d{2}\s+(?:19|20)\d{2}\b"
    rf"|\b(?:{pat.MONTHS})[a-zA-Z]*\.?\s+\d{{4}}\b"
    r"|\b(?:19|20)\d{2}\b)",
    re.IGNORECASE,
)


def _find_heading_spans(text: str) -> List[Tuple[int, int, str]]:
    """
    Locate resume section headings conservatively.

    For multi-line text, prefer standalone heading lines so ordinary prose
    words like "experience" or "skills" inside a sentence are not treated
    as section headers. For single-line OCR output, require ALL-CAPS
    heading tokens (e.g. "WORK EXPERIENCE", "EDUCATION").
    """
    if not text:
        return []

    spans: List[Tuple[int, int, str]] = []
    has_newlines = "\n" in text.strip()

    if has_newlines:
        line_offset = 0
        for line in text.splitlines(keepends=True):
            stripped = line.strip()
            cleaned_line = stripped.rstrip(":-").strip()
            if cleaned_line and len(cleaned_line) <= 40:
                for name, expr in RESUME_SECTION_PATTERNS:
                    if re.fullmatch(expr, cleaned_line, re.IGNORECASE):
                        spans.append((line_offset, line_offset + len(line), name))
                        break
            line_offset += len(line)
    else:
        for m in _COMBINED_HEADING_RE.finditer(text):
            sec_name = m.lastgroup
            if not sec_name:
                continue
            matched_text = m.group(sec_name).strip()
            # On single-line OCR text, require ALL-CAPS (at least 4 alpha chars)
            # to avoid splitting on prose words like "built scalable experience".
            if matched_text == matched_text.upper() and sum(c.isalpha() for c in matched_text) >= 4:
                prefix = text[:m.start(sec_name)].rstrip()
                if prefix and prefix[-1].isalpha() and prefix[-1].islower():
                    if sec_name not in _STRONG_RESUME_SECTIONS:
                        continue
                spans.append((m.start(sec_name), m.end(), sec_name))

    # Deduplicate overlapping spans keeping earliest match
    spans.sort(key=lambda x: x[0])
    filtered: List[Tuple[int, int, str]] = []
    last_end = -1
    for start, end, name in spans:
        if start >= last_end:
            filtered.append((start, end, name))
            last_end = end

    return filtered


def detect_document_type(raw_text: str) -> str:
    """
    Conservatively detect whether raw text is a resume.

    Returns "resume" only when at least 3 distinct strong resume sections
    are detected (or 2 strong sections plus clear contact/social signals
    like an email, github, or linkedin URL). Otherwise returns "generic".
    """
    if not raw_text or not raw_text.strip():
        return "generic"

    spans = _find_heading_spans(raw_text)
    strong_found = {name for _, _, name in spans if name in _STRONG_RESUME_SECTIONS}

    if len(strong_found) >= 3:
        return "resume"

    if len(strong_found) >= 2:
        lowered = raw_text.lower()
        has_contact_signal = bool(
            "@" in raw_text
            or "github.com" in lowered
            or "linkedin.com" in lowered
            or re.search(r"\b(?:gmail|yahoo|outlook|hotmail)\b", lowered)
        )
        if has_contact_signal:
            return "resume"

    return "generic"


def get_header_text(raw_text: str) -> str:
    """
    Return the top header region of a resume (text before the first
    detected section heading, capped conservatively so body sections
    do not pollute name extraction).
    """
    if not raw_text:
        return ""
    spans = _find_heading_spans(raw_text)
    if spans:
        header = raw_text[:spans[0][0]].strip()
        if header:
            return header[:300]
    return raw_text[:300]


def _extract_entry_dates(block: str) -> List[str]:
    found = [re.sub(r"\s+", " ", m.group(0)).strip(" ,;:-") for m in _ENTRY_DATE_RE.finditer(block)]
    return list(dict.fromkeys(f for f in found if f))


def _format_skills(block: str) -> List[str]:
    # Strip category labels like "Languages:", "Frameworks:"
    cleaned = re.sub(
        r"\b(?:Languages|Frameworks|Databases|Tools|Libraries|Cloud|Platforms|Technologies|Other)\s*:\s*",
        ", ",
        block,
        flags=re.IGNORECASE,
    )
    parts = re.split(r"[,;|\n•/]+", cleaned)
    skills: List[str] = []
    for p in parts:
        item = re.sub(r"\s+", " ", p).strip(" .:-")
        if 2 <= len(item) <= 40:
            skills.append(item)
    return list(dict.fromkeys(skills))


def parse_resume_sections(raw_text: str) -> Dict[str, object]:
    """
    Parse detected resume sections into clean, frontend-friendly values.

    Returns a dict mapping section names to cleaned strings/lists.
    For dated sections (education, experience, internships), includes
    associated dates in `<section>_dates` when present.
    """
    spans = _find_heading_spans(raw_text)
    if not spans:
        return {}

    sections: Dict[str, object] = {}

    header = raw_text[:spans[0][0]].strip()
    if header:
        sections["contact"] = re.sub(r"\s+", " ", header).strip()

    for idx, (_start, end, name) in enumerate(spans):
        next_start = spans[idx + 1][0] if idx + 1 < len(spans) else len(raw_text)
        block = raw_text[end:next_start].strip(" :-\t\r\n")
        if not block:
            continue

        if name == "skills":
            parsed_skills = _format_skills(block)
            if parsed_skills:
                existing = sections.get("skills", [])
                if isinstance(existing, list):
                    sections["skills"] = list(dict.fromkeys(existing + parsed_skills))
        else:
            collapsed = re.sub(r"\s+", " ", block).strip()
            if name in sections and isinstance(sections[name], str):
                sections[name] = f"{sections[name]} | {collapsed}"
            else:
                sections[name] = collapsed

            if name in ("education", "experience", "internships"):
                dates = _extract_entry_dates(block)
                if dates:
                    date_key = f"{name}_dates"
                    existing_dates = sections.get(date_key, [])
                    if isinstance(existing_dates, list):
                        sections[date_key] = list(dict.fromkeys(existing_dates + dates))

    return sections
