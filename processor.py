import cv2
import numpy as np
import pytesseract
import re
import os
import shutil
import logging
from pdf2image import convert_from_path
from pdf2image.exceptions import (
    PDFInfoNotInstalledError,
    PDFPageCountError,
    PDFPopplerTimeoutError,
    PDFSyntaxError,
)
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)


def _get_positive_int_env(name, default):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("Invalid integer value for %s (%r); using default %d.", name, raw, default)
        return default
    if value <= 0:
        logger.warning("%s must be a positive integer (got %d); using default %d.", name, value, default)
        return default
    return value


class DocumentProcessingError(ValueError):
    """Raised when an uploaded document is unreadable, corrupt, or encrypted."""


OCR_TIMEOUT = _get_positive_int_env("OCR_TIMEOUT", 60)
PDF_RENDER_TIMEOUT = _get_positive_int_env("PDF_RENDER_TIMEOUT", 25)
MAX_IMAGE_DIM = _get_positive_int_env("MAX_IMAGE_DIM", 2000)
if os.name == "nt":
    _default_tess = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    if os.path.exists(_default_tess):
        pytesseract.pytesseract.tesseract_cmd = _default_tess
else:
    _linux_tess = shutil.which("tesseract")
    if _linux_tess:
        pytesseract.pytesseract.tesseract_cmd = _linux_tess
POPPLER_PATH = os.getenv("POPPLER_PATH")
def _get_poppler_path():
    if POPPLER_PATH and os.path.exists(POPPLER_PATH):
        return POPPLER_PATH

    return None
def _deskew(gray):
    try:
        coords = np.column_stack(np.where(gray < 255))

        if coords.shape[0] < 10:
            return gray

        angle = cv2.minAreaRect(coords)[-1]

        if angle < -45:
            angle = -(90 + angle)
        else:
            angle = -angle

        if abs(angle) < 0.1 or abs(angle) > 45:
            return gray

        (h, w) = gray.shape[:2]
        center = (w // 2, h // 2)

        M = cv2.getRotationMatrix2D(center, angle, 1.0)

        rotated = cv2.warpAffine(
            gray,
            M,
            (w, h),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_REPLICATE,
        )

        return rotated

    except Exception:
        return gray


def _sharpen(gray):
    try:
        kernel = np.array([
            [0, -1, 0],
            [-1, 5, -1],
            [0, -1, 0]
        ])

        return cv2.filter2D(gray, -1, kernel)

    except Exception:
        return gray

def _resize_if_large(img, max_dim=MAX_IMAGE_DIM):
    h, w = img.shape[:2]
    largest = max(h, w)
    if largest > max_dim:
        scale = max_dim / float(largest)
        new_w = max(1, round(w * scale))
        new_h = max(1, round(h * scale))
        img = cv2.resize(img, (new_w, new_h), interpolation=cv2.INTER_AREA)
    return img


def preprocess_image(image_path):
    gray = cv2.imread(image_path, cv2.IMREAD_GRAYSCALE)

    if gray is None:
        raise ValueError("Image not loaded properly.")

    gray = _resize_if_large(gray)

    _, processed = cv2.threshold(
        gray,
        0,
        255,
        cv2.THRESH_BINARY + cv2.THRESH_OTSU
    )

    return processed

def preprocess_pil_image(pil_img):
    gray = np.array(pil_img.convert("L"))
    gray = _resize_if_large(gray)

    _, processed = cv2.threshold(
        gray,
        0,
        255,
        cv2.THRESH_BINARY + cv2.THRESH_OTSU
    )

    return processed


def clean_text(text):
    """
    Clean OCR output while preserving numeric commas (e.g. Rs. 1,250.00).
    """
    text = text.replace("\n", " ")
    text = re.sub(r'[^a-zA-Z0-9@.,$:/\-\s]', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()

def extract_text(file_path):
    """
    Full OCR pipeline — handles both images and PDFs
    """

    config = r'--oem 3 --psm 3'

    # PDF
    if file_path.lower().endswith(".pdf"):
        try:
            poppler_path = _get_poppler_path()
            convert_kwargs = {
                "dpi": 120,
                "first_page": 1,
                "last_page": 1,
                "grayscale": True,
                "timeout": PDF_RENDER_TIMEOUT,
            }
            if poppler_path:
                convert_kwargs["poppler_path"] = poppler_path

            pages = convert_from_path(file_path, **convert_kwargs)

            all_text = ""

            for page in pages:
                try:
                    processed = preprocess_pil_image(page)
                    raw_text = pytesseract.image_to_string(
                        processed,
                        config=config,
                        timeout=OCR_TIMEOUT
                    )
                    all_text += raw_text + " "
                    del processed
                finally:
                    page.close()

            del pages
            return clean_text(all_text)

        except PDFPopplerTimeoutError as e:
            logger.error("PDF rendering timed out after %ss for %s", PDF_RENDER_TIMEOUT, file_path)
            raise TimeoutError(f"PDF rendering timed out after {PDF_RENDER_TIMEOUT} seconds.") from e
        except PDFInfoNotInstalledError:
            logger.exception("Poppler is not installed or unavailable for %s", file_path)
            raise
        except (PDFPageCountError, PDFSyntaxError) as e:
            err_lower = str(e).lower()
            logger.warning("PDF could not be read for %s: %s", file_path, e)
            if "password" in err_lower or "encrypted" in err_lower:
                raise DocumentProcessingError("Password-protected PDF files are not supported.") from e
            raise DocumentProcessingError("Corrupt or unreadable PDF file.") from e
        except RuntimeError as e:
            if "timeout" in str(e).lower():
                logger.error("PDF OCR timed out after %ss for %s", OCR_TIMEOUT, file_path)
                raise TimeoutError(f"OCR processing timed out after {OCR_TIMEOUT} seconds.") from e
            logger.exception("PDF OCR failed for %s", file_path)
            return ""
        except Exception as e:
            err_lower = str(e).lower()
            if "password" in err_lower or "encrypted" in err_lower:
                logger.warning("Encrypted PDF rejected for %s: %s", file_path, e)
                raise DocumentProcessingError("Password-protected PDF files are not supported.") from e
            logger.exception("PDF OCR failed for %s", file_path)
            return ""

    # Image
    else:
        try:
            processed = preprocess_image(file_path)

            raw_text = pytesseract.image_to_string(
                processed,
                config=config,
                timeout=OCR_TIMEOUT
            )
            del processed

            return clean_text(raw_text)

        except ValueError as e:
            logger.warning("Image could not be loaded for %s: %s", file_path, e)
            raise DocumentProcessingError("Corrupt or unreadable image file.") from e
        except RuntimeError as e:
            if "timeout" in str(e).lower():
                logger.error("Image OCR timed out after %ss for %s", OCR_TIMEOUT, file_path)
                raise TimeoutError(f"OCR processing timed out after {OCR_TIMEOUT} seconds.") from e
            logger.exception("Image OCR failed for %s", file_path)
            return ""
        except Exception:
            logger.exception("Image OCR failed for %s", file_path)
            return ""


if __name__ == "__main__":
    path = "test_image.png"
    print(extract_text(path))