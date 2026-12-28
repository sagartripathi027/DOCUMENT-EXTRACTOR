import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
from datetime import date
from unittest.mock import MagicMock, patch

from openpyxl import load_workbook

import app as app_module
from backend import document_analyzer as da
from backend import excel_exporter as ee
from backend import result_store as rs
import parser as parser_mod


class _FakeUrlResponse:
    def __init__(self, body_dict):
        self._bytes = json.dumps(body_dict).encode("utf-8")

    def read(self):
        return self._bytes

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class TestResultStore(unittest.TestCase):
    def test_save_load_and_reject_traversal(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rid = rs.save_result({"status": "success", "data": {"email": "a@example.com"}}, store_dir=tmpdir, ttl_seconds=60)
            self.assertTrue(rs.is_valid_result_id(rid))
            loaded = rs.load_result(rid, store_dir=tmpdir, ttl_seconds=60)
            self.assertEqual(loaded["data"]["email"], "a@example.com")

            # Traversal / invalid IDs strictly rejected
            for bad in ("../etc/passwd", "../../secret", "not-a-uuid", "", "12345"):
                self.assertFalse(rs.is_valid_result_id(bad))
                self.assertIsNone(rs.load_result(bad, store_dir=tmpdir, ttl_seconds=60))

    def test_ttl_expiry_prunes_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rid = rs.save_result({"ok": True}, store_dir=tmpdir, ttl_seconds=1)
            path = os.path.join(tmpdir, f"{rid}.json")
            self.assertTrue(os.path.isfile(path))
            # Backdate mtime to simulate expiration
            old_time = time.time() - 10
            os.utime(path, (old_time, old_time))
            self.assertIsNone(rs.load_result(rid, store_dir=tmpdir, ttl_seconds=1))
            self.assertFalse(os.path.exists(path))


class TestDocumentAnalyzer(unittest.TestCase):
    def test_fallback_without_api_key_supports_resume_and_generic(self):
        resume_text = (
            "JANE DOE\njanedoe200 gmailcou | +91 9179039611\n"
            "SUMMARY\nBackend developer\n"
            "TECHNICAL SKILLS\nPython, Flask, SQL\n"
            "EDUCATION\nB.Tech CS, 2022 - 2026\n"
        )
        parsed = parser_mod.parse_structured_data(resume_text)
        analyzer = da.DocumentAnalyzer(api_key="", enabled=False)
        res = analyzer.analyze(resume_text, parsed)
        self.assertEqual(res["source"], "rule_based_fallback")
        self.assertEqual(res["document_type"], "resume")
        self.assertEqual(res["raw_text"], resume_text)
        names = [s["name"] for s in res["sheets"]]
        self.assertIn("Profile", names)
        self.assertIn("Skills", names)
        self.assertIn("Education", names)

    def test_fallback_requested_fields_builds_extracted_fields_sheet(self):
        text = "Email: jane@example.com Dept: Sales"
        parsed = parser_mod.parse_requested_fields(text, ["Email", "Dept", "MissingField"])
        analyzer = da.DocumentAnalyzer(api_key="fake-key", enabled=True)
        with patch("urllib.request.urlopen") as mock_open:
            res = analyzer.analyze(text, parsed, requested_fields=["Email", "Dept", "MissingField"])
        mock_open.assert_not_called()
        self.assertEqual(res["sheets"][0]["name"], "Extracted Fields")
        self.assertEqual(len(res["sheets"][0]["rows"]), 3)
        self.assertIn("2:1", res["sheets"][0]["cell_flags"])
        self.assertEqual(res["sheets"][0]["cell_flags"]["2:1"]["status"], "missing")

    def test_gemini_rest_success_uses_header_key_and_normalizes_schema(self):
        gemini_output = {
            "document_type": "invoice",
            "title": "Invoice INV-42",
            "warnings": ["Check tax rate"],
            "sheets": [
                {
                    "name": "Summary: 2026/Q1?*VeryLongSheetNameHere",
                    "columns": ["Field", "Value"],
                    "rows": [["Invoice No", "INV-42"], ["Vendor"]],  # ragged row padded
                    "cell_flags": {"1:1": {"status": "missing", "reason": "Absent"}},
                },
                {
                    "name": "Summary: 2026/Q1?*VeryLongSheetNameHere",  # duplicate name deduped
                    "columns": ["Description", "Amount"],
                    "rows": [["Widget", "1,250.00"]],
                    "cell_flags": {"0:1": {"status": "uncertain", "reason": "Blurry digit"}},
                },
            ],
        }
        fake_resp = _FakeUrlResponse({"candidates": [{"content": {"parts": [{"text": f"```json\n{json.dumps(gemini_output)}\n```"}]}}]})
        captured_req = {}

        def _fake_urlopen(req, timeout=None):
            captured_req["url"] = req.full_url
            captured_req["headers"] = dict(req.header_items())
            captured_req["timeout"] = timeout
            return fake_resp

        analyzer = da.DocumentAnalyzer(api_key="super-secret-test-key", model="gemini-3.5-flash-lite", timeout=20, enabled=True)
        with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            res = analyzer.analyze("RAW OCR TEXT", {"email": None})

        # API key MUST be in header, NOT URL query string
        self.assertNotIn("super-secret-test-key", captured_req["url"])
        self.assertEqual(captured_req["headers"].get("X-goog-api-key"), "super-secret-test-key")
        self.assertEqual(captured_req["timeout"], 20)
        self.assertEqual(res["source"], "gemini")
        self.assertEqual(res["model"], "gemini-3.5-flash-lite")
        self.assertEqual(res["raw_text"], "RAW OCR TEXT")
        self.assertEqual(len(res["sheets"]), 2)
        self.assertNotEqual(res["sheets"][0]["name"], res["sheets"][1]["name"])
        self.assertLessEqual(len(res["sheets"][0]["name"]), 31)
        self.assertEqual(res["sheets"][0]["rows"][1], ["Vendor", ""])
        self.assertEqual(res["sheets"][1]["cell_flags"]["0:1"]["status"], "uncertain")

    def test_gemini_http_error_and_timeout_fallback_without_leaking_key(self):
        secret = "AIza-FAKE-TEST-SECRET-123"
        analyzer = da.DocumentAnalyzer(api_key=secret, enabled=True)
        http_err = urllib.error.HTTPError("https://example.com", 429, "Too Many Requests", {}, None)
        with patch("urllib.request.urlopen", side_effect=http_err):
            res = analyzer.analyze("Invoice No: INV-1", {"dates": [], "amounts": [], "email": None, "phones": [], "names": []})
        self.assertEqual(res["source"], "rule_based_fallback")
        self.assertEqual(res["document_type"], "invoice")
        self.assertNotIn(secret, json.dumps(res))

        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            res2 = analyzer.analyze("Marksheet Roll No: 123", {"dates": [], "amounts": [], "email": None, "phones": [], "names": []})
        self.assertEqual(res2["source"], "rule_based_fallback")
        self.assertEqual(res2["document_type"], "marksheet")
        self.assertNotIn(secret, json.dumps(res2))


class TestExcelExporter(unittest.TestCase):
    def test_generates_multisheet_styled_xlsx_with_types_and_formula_escaping(self):
        payload = {
            "filename": "report../bad?.pdf",
            "sheets": [
                {
                    "name": "Summary",
                    "columns": ["Field", "Value", "Date", "Phone", "Total"],
                    "rows": [
                        ["Edited Field", "=SUM(A1:A10)", "2026-02-15", "+91 9179039611", "Rs. 1,250.00"],
                        ["Formula 2", "+cmd|' /C calc'!A0", "", "0123456789", "-42.50"],
                    ],
                    "cell_flags": {"0:1": {"status": "uncertain", "reason": "Check"}},
                },
                {
                    "name": "Line Items",
                    "columns": ["Description", "Qty", "Amount"],
                    "rows": [["Service A", "3", "750.00"]],
                },
            ],
        }
        buf, fname = ee.build_excel_workbook(payload)
        self.assertTrue(fname.endswith(".xlsx"))
        self.assertNotIn("..", fname)
        self.assertNotIn("?", fname)

        wb = load_workbook(buf, data_only=False)
        self.assertEqual(wb.sheetnames, ["Summary", "Line Items"])

        ws = wb["Summary"]
        self.assertEqual(ws.freeze_panes, "A2")
        self.assertEqual(ws["A1"].font.bold, True)
        # Formula injection neutralized
        self.assertEqual(ws["B2"].data_type, "s")
        self.assertTrue(ws["B2"].value.startswith("'="))
        self.assertEqual(ws["B3"].data_type, "s")
        self.assertTrue(ws["B3"].value.startswith("'+"))
        # Native date & numeric typing
        self.assertEqual(ws["C2"].value.date(), date(2026, 2, 15))
        self.assertEqual(ws["E2"].value, 1250.0)
        self.assertEqual(ws["E3"].value, -42.5)
        # Phone & leading-zero kept as text
        self.assertEqual(ws["D2"].data_type, "s")
        self.assertEqual(ws["D3"].value, "0123456789")
        # Column width clamped reasonably
        self.assertGreaterEqual(ws.column_dimensions["A"].width, 12)
        self.assertLessEqual(ws.column_dimensions["A"].width, 50)

    def test_validation_rejects_invalid_and_oversized_payloads(self):
        for bad in (
            "not-a-dict",
            {"sheets": []},
            {"sheets": [{"columns": [], "rows": []}]},
            {"sheets": [{"columns": ["A"], "rows": [["1", "2"]]}]},
            {"sheets": [{"columns": ["A"], "rows": [[{"nested": "bad"}]]}]},
            {"sheets": [{"columns": [f"C{i}" for i in range(41)], "rows": []}]},
        ):
            with self.assertRaises(ValueError):
                ee.build_excel_workbook(bad)

    def test_long_cell_value_preserved_in_full_with_wrap_and_row_height(self):
        long_desc = (
            "Built an end-to-end document extraction platform using Flask, Tesseract OCR, "
            "OpenCV preprocessing, pdf2image, Poppler, rule-based parsing, and OpenPyXL "
            "multi-sheet Excel export. " * 4
        ).strip()
        self.assertGreater(len(long_desc), 500)
        buf, _fname = ee.build_excel_workbook({
            "filename": "resume.pdf",
            "sheets": [{
                "name": "Projects",
                "columns": ["Project", "Description"],
                "rows": [["Doc Extractor", long_desc]],
            }],
        })
        wb = load_workbook(buf)
        ws = wb["Projects"]
        self.assertEqual(ws["B2"].value, long_desc)
        self.assertTrue(ws["B2"].alignment.wrap_text)
        self.assertGreater(ws.row_dimensions[2].height, 40)

    def test_inferred_or_malformed_email_flagged_uncertain_and_note_not_missing(self):
        # 1. OCR-repaired email in rule-based fallback (not verbatim in raw OCR text)
        raw_ocr = "JANE DOE\njanedoe200 gmailcou\nSUMMARY\nBackend Dev\nSKILLS\nPython\nEDUCATION\nB.Tech 2022 - 2026"
        parsed = parser_mod.parse_structured_data(raw_ocr)
        analyzer = da.DocumentAnalyzer(api_key="", enabled=False)
        res = analyzer.analyze(raw_ocr, parsed)
        profile = next(s for s in res["sheets"] if s["name"] == "Profile")
        email_row = next(i for i, r in enumerate(profile["rows"]) if r[0] == "Email")
        self.assertEqual(profile["rows"][email_row][1], "janedoe200@gmail.com")
        self.assertEqual(profile["cell_flags"][f"{email_row}:1"]["status"], "uncertain")
        # Verified Name row has empty Note column — must NOT be flagged missing
        name_row = next(i for i, r in enumerate(profile["rows"]) if r[0] == "Name")
        self.assertNotIn(f"{name_row}:3", profile["cell_flags"])

        # 2. Verbatim valid email is NOT flagged uncertain
        raw_ok = "JANE DOE\njane.doe@example.com\nSUMMARY\nBackend Dev\nSKILLS\nPython\nEDUCATION\nB.Tech 2022 - 2026"
        parsed_ok = parser_mod.parse_structured_data(raw_ok)
        res_ok = analyzer.analyze(raw_ok, parsed_ok)
        profile_ok = next(s for s in res_ok["sheets"] if s["name"] == "Profile")
        email_row_ok = next(i for i, r in enumerate(profile_ok["rows"]) if r[0] == "Email")
        self.assertNotIn(f"{email_row_ok}:1", profile_ok["cell_flags"])

        # 3. Malformed email passed through from Gemini output is flagged uncertain
        normalized = da.normalize_analysis(
            {
                "document_type": "resume",
                "sheets": [{
                    "name": "Profile",
                    "columns": ["Name", "Email"],
                    "rows": [["Jane Doe", "janedoe200 gmailcou"]],
                }],
            },
            raw_text="Jane Doe janedoe200 gmailcou",
            source="gemini",
            model="gemini-3.5-flash-lite",
        )
        self.assertEqual(normalized["sheets"][0]["cell_flags"]["0:1"]["status"], "uncertain")


class TestSpreadsheetRoutes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.res_dir = tempfile.TemporaryDirectory()
        self.orig_upload = app_module.app.config["UPLOAD_FOLDER"]
        self.orig_store = app_module.Config.RESULT_STORE_DIR
        app_module.app.config["UPLOAD_FOLDER"] = self.tmpdir.name
        app_module.Config.RESULT_STORE_DIR = self.res_dir.name
        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()

    def tearDown(self):
        app_module.app.config["UPLOAD_FOLDER"] = self.orig_upload
        app_module.Config.RESULT_STORE_DIR = self.orig_store
        self.tmpdir.cleanup()
        self.res_dir.cleanup()

    def test_end_to_end_extract_results_page_and_excel_export(self):
        sample = "Name: Jane Doe\nEmail: jane@example.com\nPhone: 9179039611\nTotal: Rs. 1,250.00"
        with patch.object(app_module, "extract_text", return_value=sample), \
             patch.object(app_module.Config, "GEMINI_API_KEY", ""), \
             patch.object(app_module.Config, "USE_GEMINI", False):
            r = self.client.post(
                "/extract",
                data={"file": (io.BytesIO(b"img"), "sample.png")},
                content_type="multipart/form-data",
            )
        self.assertEqual(r.status_code, 200)
        payload = r.get_json()
        self.assertEqual(payload["status"], "success")
        self.assertIn("data", payload)
        self.assertIn("analysis", payload)
        self.assertIn("result_id", payload)
        self.assertEqual(payload["redirect_url"], f"/results/{payload['result_id']}")
        self.assertEqual(r.headers.get("Cache-Control"), "no-store")
        self.assertEqual(os.listdir(self.tmpdir.name), [])

        # Results HTML page
        page = self.client.get(payload["redirect_url"])
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"spreadsheetCard", page.data)
        self.assertEqual(page.headers.get("X-Content-Type-Options"), "nosniff")

        # Results JSON API
        api_res = self.client.get(f"/api/results/{payload['result_id']}")
        self.assertEqual(api_res.status_code, 200)
        self.assertEqual(api_res.headers.get("Cache-Control"), "no-store")
        self.assertEqual(api_res.get_json()["analysis"]["raw_text"], sample)

        # Invalid result IDs -> 404
        self.assertEqual(self.client.get("/results/not-a-valid-id").status_code, 404)
        self.assertEqual(self.client.get("/api/results/not-a-valid-id").status_code, 404)

        # Export edited spreadsheet
        edited = api_res.get_json()["analysis"]
        edited["sheets"][0]["rows"][0][1] = "Jane Edited"
        exp = self.client.post(
            "/api/export/excel",
            json={"filename": "edited.png", "sheets": edited["sheets"]},
        )
        self.assertEqual(exp.status_code, 200)
        self.assertEqual(exp.mimetype, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.assertEqual(exp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn(".xlsx", exp.headers.get("Content-Disposition", ""))

        wb = load_workbook(io.BytesIO(exp.data))
        ws = wb.active
        self.assertEqual(ws["B2"].value, "Jane Edited")

    def test_custom_fields_also_returns_redirect_and_spreadsheet(self):
        with patch.object(app_module, "extract_text", return_value="Email: jane@example.com Phone: 9179039611"):
            r = self.client.post(
                "/extract",
                data={"file": (io.BytesIO(b"img"), "doc.png"), "fields": "Email, Phone"},
                content_type="multipart/form-data",
            )
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertTrue(j["redirect_url"].startswith("/results/"))
        self.assertEqual(j["analysis"]["sheets"][0]["name"], "Extracted Fields")
        self.assertEqual(j["data"]["email"], "jane@example.com")

    def test_export_rejects_bad_requests_with_400(self):
        self.assertEqual(self.client.post("/api/export/excel", data="not json", content_type="text/plain").status_code, 400)
        self.assertEqual(self.client.post("/api/export/excel", json={"sheets": []}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
