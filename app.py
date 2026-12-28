import os
import time
import uuid
import logging
from flask import Flask, request, render_template, jsonify, send_file
from werkzeug.utils import secure_filename
from processor import DocumentProcessingError, extract_text
from parser import parse_structured_data, parse_requested_fields, get_supported_fields
from backend.config import get_config
from backend.document_analyzer import DocumentAnalyzer
from backend.excel_exporter import build_excel_workbook
from backend.result_store import is_valid_result_id, load_result, save_result

# Initialize Flask app
app = Flask(__name__)

# CONFIGURATION
Config = get_config()

app.config['SECRET_KEY'] = Config.SECRET_KEY
app.config['UPLOAD_FOLDER'] = Config.UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = Config.MAX_CONTENT_LENGTH

# Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Ensure upload folder exists
os.makedirs(Config.UPLOAD_FOLDER, exist_ok=True)


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    return response


@app.errorhandler(413)
def handle_file_too_large(_err):
    max_bytes = app.config.get("MAX_CONTENT_LENGTH") or Config.MAX_CONTENT_LENGTH
    max_mb = max_bytes / (1024 * 1024)
    label = f"{int(max_mb)}" if max_mb.is_integer() else f"{max_mb:.1f}"
    return jsonify({"error": f"File is too large. Maximum size is {label} MB."}), 413


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in Config.ALLOWED_EXTENSIONS


def _parse_requested_fields_param():
    """
    Accepts requested fields from either:
      - form field 'fields' as a comma-separated and/or newline-separated
        string (e.g. from the <textarea name="fields"> in index.html)
          e.g. "Name, Email, GST" or "Name\nEmail\nGST"
      - repeated form/query fields 'fields'
          e.g. fields=Name&fields=Email
      - JSON body key 'fields' as a list (if request is JSON)
    Returns a list[str] (possibly empty) — empty means "no fields
    requested", which triggers the legacy full-extraction behavior.
    """
    import re

    def _split_field_string(raw):
        # Split on commas AND newlines/carriage returns in one pass
        return [f.strip() for f in re.split(r'[,\r\n]+', raw) if f.strip()]

    fields = []

    # multipart/form-data or x-www-form-urlencoded, repeated keys
    form_fields = request.form.getlist('fields')
    if form_fields:
        for item in form_fields:
            fields.extend(_split_field_string(item))

    # query string fallback (?fields=Name,Email)
    if not fields:
        query_fields = request.args.getlist('fields')
        for item in query_fields:
            fields.extend(_split_field_string(item))

    # JSON body fallback (if client sent application/json alongside file
    # is unusual for multipart, but support a pure-JSON 'fields' key
    # defensively in case someone sends fields via a JSON field).
    if not fields and request.is_json:
        try:
            body = request.get_json(silent=True) or {}
            json_fields = body.get('fields')
            if isinstance(json_fields, list):
                fields.extend([str(f).strip() for f in json_fields if str(f).strip()])
            elif isinstance(json_fields, str):
                fields.extend(_split_field_string(json_fields))
        except Exception:
            pass

    return fields


@app.route('/')
def index():
    return render_template('index.html', gemini_enabled=bool(Config.USE_GEMINI and Config.GEMINI_API_KEY))


@app.route('/results/<result_id>', methods=['GET'])
def results_page(result_id):
    if not is_valid_result_id(result_id):
        return jsonify({"error": "Result not found."}), 404
    return render_template('results.html', result_id=result_id)


@app.route('/api/results/<result_id>', methods=['GET'])
def get_result_api(result_id):
    if not is_valid_result_id(result_id):
        return jsonify({"error": "Result not found."}), 404
    payload = load_result(result_id)
    if payload is None:
        return jsonify({"error": "Result not found or expired."}), 404
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store"
    return response, 200


@app.route('/api/export/excel', methods=['POST'])
def export_excel_api():
    if not request.is_json:
        return jsonify({"error": "Request body must be JSON."}), 400
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": "Invalid JSON payload."}), 400
    try:
        xlsx_buffer, download_name = build_excel_workbook(payload)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        logger.exception("Unhandled error during Excel export")
        return jsonify({"error": "Failed to generate Excel workbook."}), 500

    response = send_file(
        xlsx_buffer,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=download_name,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route('/health', methods=['GET'])
def health():
    return jsonify({"status": "ok"}), 200


@app.route('/fields', methods=['GET'])
def list_fields():
    """
    New introspection endpoint — lists all field names the engine
    natively understands (custom/unknown field names are still
    accepted at /extract via the generic fallback).
    """
    return jsonify({
        "status": "success",
        "supported_fields": get_supported_fields()
    })


@app.route('/extract', methods=['POST'])
def handle_extraction():

    if 'file' not in request.files:
        return jsonify({"error": "No file uploaded"}), 400

    file = request.files['file']

    if file.filename == '':
        return jsonify({"error": "No file selected"}), 400

    if not allowed_file(file.filename):
        return jsonify({"error": "Only PNG, JPG, JPEG, TIFF, BMP, and PDF files are allowed"}), 400

    filepath = None  # safety

    try:
        ext = file.filename.rsplit('.', 1)[1].lower()
        filename = secure_filename(file.filename)
        if not filename or '.' not in filename:
            filename = f"upload.{ext}"
        unique_filename = f"{uuid.uuid4().hex}_{filename}"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
        file.save(filepath)

        # Validate requested fields BEFORE running OCR to reject abusive requests early.
        requested_fields = _parse_requested_fields_param()
        max_fields = Config.MAX_REQUESTED_FIELDS
        if len(requested_fields) > max_fields:
            return jsonify({
                "error": f"Too many requested fields. Maximum allowed is {max_fields}."
            }), 400

        logger.info(f"Processing file: {filename}")

        start = time.time()
        logger.info("OCR Started")

        raw_text = extract_text(filepath)

        logger.info(f"OCR Finished in {time.time() - start:.2f} sec")

        if not raw_text.strip():
            return jsonify({"error": "No text detected"}), 422

        logger.info(f"Requested Fields: {requested_fields}")
        
        if requested_fields:
            start = time.time()
            logger.info("Parser Started")

            structured_output = parse_requested_fields(
                raw_text,
                requested_fields,
                allow_custom_fields=Config.ALLOW_CUSTOM_FIELDS,
            )

            logger.info(f"Parser Finished in {time.time() - start:.2f} sec")
        else:
            start = time.time()
            logger.info("Parser Started")

            structured_output = parse_structured_data(raw_text)

            logger.info(f"Parser Finished in {time.time() - start:.2f} sec")

        # Build structured spreadsheet analysis (Gemini REST if configured, else deterministic fallback)
        analyzer = DocumentAnalyzer()
        analysis = analyzer.analyze(
            raw_text,
            structured_output,
            requested_fields=requested_fields or None,
        )

        response_payload = {
            "status": "success",
            "filename": filename,
            "data": structured_output,
            "analysis": analysis,
        }
        result_id = save_result(response_payload)
        redirect_url = f"/results/{result_id}"
        response_payload["result_id"] = result_id
        response_payload["redirect_url"] = redirect_url

        response = jsonify(response_payload)
        response.headers["Cache-Control"] = "no-store"
        return response

    except DocumentProcessingError as e:
        logger.warning(f"Unreadable document: {str(e)}")
        return jsonify({"error": str(e)}), 422

    except TimeoutError as e:
        logger.error(f"OCR Timeout: {str(e)}")
        return jsonify({"error": "OCR processing timed out. Please try a smaller or clearer document."}), 504

    except Exception:
        logger.exception("Unhandled error during extraction")
        return jsonify({"error": "Internal processing error."}), 500

    finally:
        if filepath and os.path.exists(filepath):
            try:
                os.remove(filepath)
            except OSError as cleanup_err:
                logger.warning(f"Failed to remove temp file {filepath}: {cleanup_err}")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=Config.DEBUG)