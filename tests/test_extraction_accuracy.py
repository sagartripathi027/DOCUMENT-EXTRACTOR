import unittest

import parser as parser_mod
from backend import extractor as ext
from backend import resume_parser as rp


SYNTHETIC_RESUME = """
JANE DOE
Software Engineer
+91 9179039611 | janedoe200 gmailcou | github.com/janedoe-dev | linkedin.com/in/janedoe-dev | janedoe.dev
SUMMARY
Full Stack Developer experienced in React Node.js Docker PostgreSQL and REST APIs.
TECHNICAL SKILLS
Languages: Python, Java, TypeScript, SQL
Frameworks: Flask, FastAPI, Express.js, Spring Boot
WORK EXPERIENCE
Backend Intern, Acme Systems, June 2024 - August 2024
Built Scalable Microservices using Python and Docker.
PROJECTS
Smart Invoice Parser - Built OCR Pipeline using Tesseract and OpenCV.
EDUCATION
B.Tech Computer Science, National Institute of Technology, 2022 - 2026
Senior Secondary School, 2021 2022
CERTIFICATIONS
Cloud Foundations Certificate 2024
"""

SYNTHETIC_INVOICE = """
INVOICE
Invoice No: INV-2026-042
Date: 2026-02-10
Company: Northwind Traders
Email: billing@northwind.example
Phone: +91 9876543210
Total Amount: Rs. 1,250.00
"""


class TestEmailExtraction(unittest.TestCase):
    def test_correct_email(self):
        self.assertEqual(ext.extract_email("Contact: jane.doe@example.com"), "jane.doe@example.com")

    def test_missing_at_sign(self):
        self.assertEqual(ext.extract_email("Email: janedoe200 gmail.com"), "janedoe200@gmail.com")

    def test_missing_dot(self):
        self.assertEqual(ext.extract_email("Email: janedoe200@gmailcom"), "janedoe200@gmail.com")

    def test_gmailcou_ocr_corruption_and_raw_text_preserved(self):
        raw = "Reach me at pragatimis200 gmailcou for details"
        parsed = parser_mod.parse_structured_data(raw)
        self.assertEqual(parsed["email"], "pragatimis200@gmail.com")
        self.assertEqual(parsed["raw_text"], raw)

    def test_ambiguous_stopword_candidates_rejected(self):
        self.assertIsNone(ext.extract_email("email gmailcou"))
        self.assertIsNone(ext.extract_email("contact yahoo"))
        self.assertIsNone(ext.extract_email("visit gmail.com today"))

    def test_multiple_emails(self):
        emails = ext.extract_emails("Primary: alice@example.com Backup: bob.smith@company.org alice@example.com")
        self.assertEqual(emails, ["alice@example.com", "bob.smith@company.org"])

    def test_invalid_email_strings(self):
        for bad in ("not-an-email", "@@example.com", "foo@bar", "user@.com"):
            self.assertIsNone(ext.extract_email(bad), bad)


class TestPhoneExtraction(unittest.TestCase):
    def test_valid_indian_and_international_formats(self):
        self.assertEqual(ext.extract_phones("Call +91 9179039611"), ["+91 9179039611"])
        self.assertEqual(ext.extract_phones("Call 9179039611"), ["+91 9179039611"])
        self.assertEqual(ext.extract_phones("Call 91-9179039611"), ["+91 9179039611"])
        self.assertEqual(ext.extract_phones("Call 09179039611"), ["+91 9179039611"])
        self.assertEqual(ext.extract_phones("US: +1 415 555 2671"), ["+1 4155552671"])

    def test_rejects_year_ranges_and_invoice_numbers(self):
        text = "B.Tech 2022–2026 | School 2021 2022 | Class 8 2021 2022 | Invoice INV-2026-042"
        self.assertEqual(ext.extract_phones(text), [])

    def test_deduplicates_normalized_numbers(self):
        text = "Mobile: +91 9179039611 | Alt: 9179039611 | Backup: 91-9179039611"
        self.assertEqual(ext.extract_phones(text), ["+91 9179039611"])

    def test_rejects_invalid_and_incomplete_numbers(self):
        self.assertEqual(ext.extract_phones("12345 6789 91790 1234567890"), [])


class TestNameExtraction(unittest.TestCase):
    def test_resume_name_without_skill_or_title_contamination(self):
        names = ext.extract_names(SYNTHETIC_RESUME)
        self.assertEqual(names, ["Jane Doe"])

    def test_rejects_headings_skills_and_companies(self):
        text = "SUMMARY\nTECHNICAL SKILLS\nReact Node\nSpring Boot\nSoftware Engineer\nGlobex Corp\nEDUCATION"
        self.assertEqual(ext.extract_names(text), [])

    def test_labeled_name_prioritized(self):
        self.assertEqual(ext.extract_names("Name: Arjun Verma\nSoftware Engineer"), ["Arjun Verma"])

    def test_month_name_person_extracted(self):
        self.assertEqual(ext.extract_names("Name: May Lin\nRole: Analyst"), ["May Lin"])
        self.assertEqual(ext.extract_names("May Lin\nSenior Analyst"), ["May Lin"])
        # Date context with month names is still rejected
        self.assertEqual(ext.extract_names("May June\n15 June 2025"), [])

    def test_single_word_name_only_when_explicitly_labeled(self):
        self.assertEqual(ext.extract_names("Name: Cher\nRole: Analyst"), ["Cher"])
        self.assertEqual(ext.extract_names("Cher\nRole: Analyst"), [])

    def test_generic_document_name_noise_removed(self):
        self.assertEqual(
            ext.extract_names("INVOICE\nCustomer Name: Deepak Patel\nTotal: Rs. 500.00"),
            ["Deepak Patel"],
        )
        self.assertEqual(
            ext.extract_names("Dear Rahul Sharma,\nThank you for applying.\nSincerely,\nPriya Nair"),
            ["Rahul Sharma", "Priya Nair"],
        )
        self.assertEqual(
            ext.extract_names("Applicant: Mayank Gupta\nCity: Pune"),
            ["Mayank Gupta"],
        )
        # Single-line collapsed form also strips trailing label word
        self.assertEqual(
            ext.extract_names("Applicant: Mayank Gupta City: Pune"),
            ["Mayank Gupta"],
        )


class TestUrlExtraction(unittest.TestCase):
    def test_github_urls_and_truncation(self):
        self.assertEqual(ext.extract_github("https://github.com/rohan-sharma."), ["github.com/rohan-sharma"])
        self.assertEqual(ext.extract_github("github.com/rohan-sharma | https://www.github.com/rohan-sharma/"), ["github.com/rohan-sharma"])
        self.assertEqual(ext.extract_github("github.com/ https://github.com"), [])
        self.assertEqual(ext.extract_github("GitHub profile is great"), [])

    def test_linkedin_urls_and_truncation(self):
        self.assertEqual(ext.extract_linkedin("https://www.linkedin.com/in/rohan-sharma/,"), ["linkedin.com/in/rohan-sharma"])
        self.assertEqual(ext.extract_linkedin("linkedin.com/in/rohan-sharma linkedin.com/in/rohan-sharma/"), ["linkedin.com/in/rohan-sharma"])
        self.assertEqual(ext.extract_linkedin("linkedin.com/in/ https://linkedin.com"), [])

    def test_portfolio_urls_with_scheme_and_filters(self):
        self.assertEqual(
            ext.extract_portfolio("https://rohansharma.io, janedoe.dev node.js react.js gmail.com https://"),
            ["rohansharma.io", "janedoe.dev"],
        )
        # Rejects domain matching email domain
        self.assertEqual(ext.extract_portfolio("Visit acme.com", email_domain="acme.com"), [])
        # Rejects ordinary file extensions and short labels
        self.assertEqual(ext.extract_portfolio("a.io file.pdf app.py index.html"), [])


class TestResumeParsingAndCompatibility(unittest.TestCase):
    def test_resume_detection_multiline_and_singleline(self):
        for sample in (SYNTHETIC_RESUME, " ".join(SYNTHETIC_RESUME.split())):
            parsed = parser_mod.parse_structured_data(sample)
            self.assertEqual(parsed["document_type"], "resume")
            self.assertEqual(parsed["email"], "janedoe200@gmail.com")
            self.assertEqual(parsed["phones"], ["+91 9179039611"])
            self.assertEqual(parsed["names"], ["Jane Doe"])
            self.assertEqual(parsed["github"], ["github.com/janedoe-dev"])
            self.assertEqual(parsed["linkedin"], ["linkedin.com/in/janedoe-dev"])
            self.assertEqual(parsed["portfolio"], ["janedoe.dev"])
            sections = parsed["resume_sections"]
            self.assertIn("summary", sections)
            self.assertIn("skills", sections)
            self.assertIn("Python", sections["skills"])
            self.assertIn("experience", sections)
            self.assertIn("experience_dates", sections)
            self.assertIn("projects", sections)
            self.assertIn("education", sections)
            self.assertIn("education_dates", sections)
            self.assertIn("certifications", sections)
            # Preserves all original API keys
            for key in ("dates", "amounts", "email", "phones", "github", "linkedin", "portfolio", "names", "raw_text"):
                self.assertIn(key, parsed)

    def test_non_resume_invoice_not_misclassified(self):
        parsed = parser_mod.parse_structured_data(SYNTHETIC_INVOICE)
        self.assertNotEqual(parsed.get("document_type"), "resume")
        self.assertNotIn("resume_sections", parsed)
        self.assertEqual(parsed["email"], "billing@northwind.example")
        self.assertEqual(parsed["phones"], ["+91 9876543210"])
        self.assertIn("Rs. 1,250.00", parsed["amounts"])


if __name__ == "__main__":
    unittest.main()
