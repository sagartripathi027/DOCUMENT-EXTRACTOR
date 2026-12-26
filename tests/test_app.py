import importlib
import io
import os
import tempfile
import unittest
import warnings
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import numpy as np
from pdf2image.exceptions import PDFPageCountError, PDFPopplerTimeoutError, PDFSyntaxError
from PIL import Image

import app as app_module
import backend.config as cfg_mod
import parser as parser_mod
import processor
from backend import patterns as pat


SAMPLE_TEXT = (
    "Name: Jane Doe Email: jane.doe@example.com Phone: 9876543210 "
    "Date: 2026-01-15 Total: Rs. 1,250.00"
)


class TestSecurityAndPatterns(unittest.TestCase):
    def test_custom_field_regex_special_chars_do_not_crash_or_inject(self):
        text = "A[B: alpha C++: 10 years (a+)+$: literal_ok"
        for field in ("A[B", "C++", "(a+)+$", "Price ($)", "Father (Name)"):
            res = parser_mod.parse_requested_fields(text, [field], allow_custom_fields=True)
            self.assertEqual(len(res), 1)
        self.assertEqual(
            parser_mod.parse_requested_fields("C++: 10 years", ["C++"], allow_custom_fields=True)["c++"],
            "10 years",
        )
        self.assertEqual(
            parser_mod.parse_requested_fields("A[B: alpha", ["A[B"], allow_custom_fields=True)["a[b"],
            "alpha",
        )
        self.assertEqual(
            parser_mod.parse_requested_fields("(a+)+$: literal_ok", ["(a+)+$"], allow_custom_fields=True)["(a+)+$"],
            "literal_ok",
        )

    def test_generic_field_pattern_escapes_aliases(self):
        pattern = pat.generic_field_pattern(["A[B", "C++", "(a+)+$"])
        self.assertIn(r"A\[B", pattern)
        self.assertIn(r"C\+\+", pattern)
        self.assertIn(r"\(a\+\)\+\$", pattern)

    def test_redos_payload_returns_quickly(self):
        evil_text = "a" * 40 + "!"
        res = parser_mod.parse_requested_fields(evil_text, ["(a+)+$"], allow_custom_fields=True)
        self.assertEqual(res, {"(a+)+$": None})


class TestConfigValidation(unittest.TestCase):
    def tearDown(self):
        for k in ("FLASK_SECRET_KEY", "MAX_CONTENT_LENGTH", "MAX_REQUESTED_FIELDS", "OCR_TIMEOUT", "PDF_RENDER_TIMEOUT", "MAX_IMAGE_DIM"):
            os.environ.pop(k, None)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            importlib.reload(cfg_mod)
        app_module.Config = cfg_mod.get_config()

    def test_secret_key_rejects_blank_and_whitespace(self):
        for ws in ("", "   ", "\t\n "):
            os.environ["FLASK_SECRET_KEY"] = ws
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                importlib.reload(cfg_mod)
            self.assertEqual(len(cfg_mod.Config.SECRET_KEY), 64)
            self.assertNotEqual(cfg_mod.Config.SECRET_KEY, "dev-secret-change-me")
            self.assertTrue(any("FLASK_SECRET_KEY" in str(w.message) for w in caught))

    def test_positive_int_env_fallbacks(self):
        for bad in ("", "   ", "abc", "0", "-5", "12.5"):
            os.environ["MAX_CONTENT_LENGTH"] = bad
            os.environ["MAX_REQUESTED_FIELDS"] = bad
            os.environ["OCR_TIMEOUT"] = bad
            os.environ["PDF_RENDER_TIMEOUT"] = bad
            os.environ["MAX_IMAGE_DIM"] = bad
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                self.assertEqual(cfg_mod._get_positive_int_env("MAX_CONTENT_LENGTH", 16 * 1024 * 1024), 16 * 1024 * 1024)
                self.assertEqual(cfg_mod._get_positive_int_env("MAX_REQUESTED_FIELDS", 50), 50)
                self.assertEqual(processor._get_positive_int_env("OCR_TIMEOUT", 60), 60)
                self.assertEqual(processor._get_positive_int_env("PDF_RENDER_TIMEOUT", 25), 25)
                self.assertEqual(processor._get_positive_int_env("MAX_IMAGE_DIM", 2000), 2000)

        os.environ["OCR_TIMEOUT"] = "45"
        os.environ["PDF_RENDER_TIMEOUT"] = "30"
        os.environ["MAX_IMAGE_DIM"] = "1600"
        self.assertEqual(processor._get_positive_int_env("OCR_TIMEOUT", 60), 45)
        self.assertEqual(processor._get_positive_int_env("PDF_RENDER_TIMEOUT", 25), 30)
        self.assertEqual(processor._get_positive_int_env("MAX_IMAGE_DIM", 2000), 1600)

    def test_debug_defaults_false(self):
        self.assertFalse(cfg_mod.Config.DEBUG)


class TestProcessor(unittest.TestCase):
    def test_clean_text_preserves_numeric_commas(self):
        cleaned = processor.clean_text("Total:\nRs. 1,250.00  Amount: $12,345.67")
        self.assertIn("Rs. 1,250.00", cleaned)
        self.assertIn("$12,345.67", cleaned)
        parsed = parser_mod.parse_structured_data(cleaned)
        self.assertIn("Rs. 1,250.00", parsed["amounts"])
        self.assertIn("$12,345.67", parsed["amounts"])

    def test_resize_if_large_extreme_dimensions_and_aspect_ratio(self):
        cases = [
            ((5000, 1), (2000, 1)),
            ((1, 5000), (1, 2000)),
            ((10000, 2), (2000, 1)),
            ((4000, 3000), (2000, 1500)),
            ((3000, 4000), (1500, 2000)),
            ((2000, 2000), (2000, 2000)),
            ((800, 600), (800, 600)),
        ]
        for (h, w), expected in cases:
            arr = np.full((h, w), 255, dtype=np.uint8)
            out = processor._resize_if_large(arr)
            self.assertEqual(out.shape, expected)

    def test_pdf_first_page_grayscale_timeout_and_close(self):
        fake_page = MagicMock(wraps=Image.new("L", (800, 1000), color=255))
        with patch.object(processor, "convert_from_path", return_value=[fake_page]) as mock_conv, \
             patch.object(processor.pytesseract, "image_to_string", return_value="Rs. 1,250.00") as mock_ocr:
            result = processor.extract_text("doc.pdf")
        self.assertEqual(result, "Rs. 1,250.00")
        kw = mock_conv.call_args.kwargs
        self.assertEqual(kw["dpi"], 120)
        self.assertEqual(kw["first_page"], 1)
        self.assertEqual(kw["last_page"], 1)
        self.assertTrue(kw["grayscale"])
        self.assertEqual(kw["timeout"], 25)
        self.assertEqual(mock_ocr.call_args.kwargs["timeout"], 60)
        self.assertTrue(fake_page.close.called)

    def test_pdf_timeout_and_errors(self):
        with patch.object(processor, "convert_from_path", side_effect=PDFPopplerTimeoutError("timeout")):
            with self.assertRaises(TimeoutError):
                processor.extract_text("hang.pdf")

        with patch.object(processor, "convert_from_path", side_effect=PDFPageCountError("Incorrect password")):
            with self.assertRaises(processor.DocumentProcessingError) as ctx:
                processor.extract_text("locked.pdf")
            self.assertIn("password", str(ctx.exception).lower())

        with patch.object(processor, "convert_from_path", side_effect=PDFSyntaxError("bad xref")):
            with self.assertRaises(processor.DocumentProcessingError) as ctx:
                processor.extract_text("corrupt.pdf")
            self.assertIn("corrupt", str(ctx.exception).lower())

    def test_image_formats_preprocess_and_corrupt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            for ext, fmt in (("png", "PNG"), ("jpg", "JPEG"), ("jpeg", "JPEG"), ("tif", "TIFF"), ("tiff", "TIFF"), ("bmp", "BMP")):
                path = os.path.join(tmpdir, f"sample.{ext}")
                Image.new("RGB", (320, 200), color=(240, 240, 240)).save(path, format=fmt)
                proc = processor.preprocess_image(path)
                self.assertEqual(proc.shape, (200, 320))
                self.assertEqual(proc.ndim, 2)

            bad_path = os.path.join(tmpdir, "corrupt.png")
            with open(bad_path, "wb") as f:
                f.write(b"not an image")
            with self.assertRaises(processor.DocumentProcessingError):
                processor.extract_text(bad_path)

    def test_ocr_timeout_raises_timeout_error(self):
        fake_page = MagicMock(wraps=Image.new("L", (400, 400), color=255))
        with patch.object(processor, "convert_from_path", return_value=[fake_page]), \
             patch.object(processor.pytesseract, "image_to_string", side_effect=RuntimeError("Tesseract process timeout")):
            with self.assertRaises(TimeoutError):
                processor.extract_text("slow.pdf")
        self.assertTrue(fake_page.close.called)


class TestFlaskApp(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_upload = app_module.app.config["UPLOAD_FOLDER"]
        self.orig_max_len = app_module.app.config["MAX_CONTENT_LENGTH"]
        app_module.app.config["UPLOAD_FOLDER"] = self.tmpdir.name
        app_module.app.config["TESTING"] = True
        self.client = app_module.app.test_client()

    def tearDown(self):
        app_module.app.config["UPLOAD_FOLDER"] = self.orig_upload
        app_module.app.config["MAX_CONTENT_LENGTH"] = self.orig_max_len
        self.tmpdir.cleanup()

    def test_health_index_fields_and_nosniff_header(self):
        for route in ("/health", "/", "/fields"):
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(self.client.get("/health").get_json(), {"status": "ok"})

    def test_all_seven_formats_accepted_and_cleaned_up(self):
        with patch.object(app_module, "extract_text", return_value=SAMPLE_TEXT):
            for ext in ("png", "jpg", "jpeg", "tif", "tiff", "bmp", "pdf"):
                r = self.client.post(
                    "/extract",
                    data={"file": (io.BytesIO(b"data"), f"doc.{ext}")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(r.status_code, 200, ext)
                self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(os.listdir(self.tmpdir.name), [])

    def test_max_requested_fields_50_allowed_51_rejected(self):
        fields_50 = ",".join(f"field_{i}" for i in range(50))
        fields_51 = ",".join(f"field_{i}" for i in range(51))
        with patch.object(app_module, "extract_text", return_value=SAMPLE_TEXT):
            r50 = self.client.post(
                "/extract",
                data={"file": (io.BytesIO(b"data"), "doc.png"), "fields": fields_50},
                content_type="multipart/form-data",
            )
            r51 = self.client.post(
                "/extract",
                data={"file": (io.BytesIO(b"data"), "doc.png"), "fields": fields_51},
                content_type="multipart/form-data",
            )
        self.assertEqual(r50.status_code, 200)
        self.assertEqual(r51.status_code, 400)
        self.assertIn("Maximum allowed is 50", r51.get_json()["error"])
        self.assertEqual(os.listdir(self.tmpdir.name), [])

    def test_custom_fields_enabled_and_disabled(self):
        text = "Email: jane.doe@example.com CustomLabel: CustomVal"
        with patch.object(app_module, "extract_text", return_value=text):
            with patch.object(app_module.Config, "ALLOW_CUSTOM_FIELDS", True):
                r_on = self.client.post(
                    "/extract",
                    data={"file": (io.BytesIO(b"data"), "doc.png"), "fields": "Email, CustomLabel"},
                    content_type="multipart/form-data",
                )
            with patch.object(app_module.Config, "ALLOW_CUSTOM_FIELDS", False):
                r_off = self.client.post(
                    "/extract",
                    data={"file": (io.BytesIO(b"data"), "doc.png"), "fields": "Email, CustomLabel"},
                    content_type="multipart/form-data",
                )
        self.assertEqual(r_on.status_code, 200)
        self.assertIn("customlabel", r_on.get_json()["data"])
        self.assertEqual(r_on.get_json()["data"]["email"], "jane.doe@example.com")
        self.assertEqual(r_off.status_code, 200)
        self.assertNotIn("customlabel", r_off.get_json()["data"])
        self.assertEqual(r_off.get_json()["data"]["email"], "jane.doe@example.com")

    def test_special_regex_field_names_no_500(self):
        with patch.object(app_module, "extract_text", return_value="A[B: ok, C++: fine, (a+)+$: safe"):
            r = self.client.post(
                "/extract",
                data={"file": (io.BytesIO(b"data"), "doc.png"), "fields": "A[B, C++, (a+)+$"},
                content_type="multipart/form-data",
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["data"], {"a[b": "ok", "c++": "fine", "(a+)+$": "safe"})

    def test_413_returns_json(self):
        app_module.app.config["MAX_CONTENT_LENGTH"] = 100
        r = self.client.post(
            "/extract",
            data={"file": (io.BytesIO(b"x" * 500), "big.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r.status_code, 413)
        self.assertEqual(r.content_type, "application/json")
        self.assertIn("too large", r.get_json()["error"].lower())
        self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")

    def test_500_hides_raw_exception_details(self):
        with patch.object(app_module, "extract_text", side_effect=RuntimeError("/secret/internal/path boom")):
            r = self.client.post(
                "/extract",
                data={"file": (io.BytesIO(b"data"), "boom.png")},
                content_type="multipart/form-data",
            )
        self.assertEqual(r.status_code, 500)
        self.assertEqual(r.get_json(), {"error": "Internal processing error."})
        self.assertEqual(os.listdir(self.tmpdir.name), [])

    def test_timeout_and_document_error_and_blank_cleanup(self):
        with patch.object(app_module, "extract_text", side_effect=TimeoutError("timed out")):
            r = self.client.post(
                "/extract",
                data={"file": (io.BytesIO(b"data"), "slow.pdf")},
                content_type="multipart/form-data",
            )
        self.assertEqual(r.status_code, 504)
        self.assertEqual(os.listdir(self.tmpdir.name), [])

        with patch.object(app_module, "extract_text", side_effect=processor.DocumentProcessingError("Password-protected PDF files are not supported.")):
            r = self.client.post(
                "/extract",
                data={"file": (io.BytesIO(b"%PDF-1.4"), "locked.pdf")},
                content_type="multipart/form-data",
            )
        self.assertEqual(r.status_code, 422)
        self.assertIn("password-protected", r.get_json()["error"].lower())
        self.assertEqual(os.listdir(self.tmpdir.name), [])

        with patch.object(app_module, "extract_text", return_value="   "):
            r = self.client.post(
                "/extract",
                data={"file": (io.BytesIO(b"data"), "blank.png")},
                content_type="multipart/form-data",
            )
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.get_json(), {"error": "No text detected"})
        self.assertEqual(os.listdir(self.tmpdir.name), [])

    def test_non_ascii_pdf_and_concurrent_uploads(self):
        seen = []

        def _cap(fp):
            seen.append(fp)
            return SAMPLE_TEXT

        with patch.object(app_module, "extract_text", side_effect=_cap):
            r = self.client.post(
                "/extract",
                data={"file": (io.BytesIO(b"%PDF-1.4"), "\u6d4b\u8bd5.pdf")},
                content_type="multipart/form-data",
            )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(seen[0].endswith(".pdf"))

        def _upload(_):
            c = app_module.app.test_client()
            return c.post(
                "/extract",
                data={"file": (io.BytesIO(b"data"), "resume.png")},
                content_type="multipart/form-data",
            ).status_code

        with patch.object(app_module, "extract_text", return_value=SAMPLE_TEXT):
            with ThreadPoolExecutor(max_workers=4) as ex:
                statuses = list(ex.map(_upload, range(8)))
        self.assertEqual(statuses, [200] * 8)
        self.assertEqual(os.listdir(self.tmpdir.name), [])


if __name__ == "__main__":
    unittest.main()
