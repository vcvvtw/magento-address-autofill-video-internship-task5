import csv
import hashlib
import io
import os
import re
import threading
from flask import Flask, g, jsonify, render_template_string, request, send_from_directory, has_request_context
import psycopg2
from psycopg2.extras import RealDictCursor
from werkzeug.middleware.proxy_fix import ProxyFix

from impressum import COMPANIES_TABLE_SQL

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ALLOWED_EXTENSIONS = {".webm", ".mp4"}

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

_schema_lock = threading.Lock()
_schema_initialized = False

UPLOAD_COMPANIES_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Upload Companies CSV</title></head>
<body>
  <h1>Import Companies CSV</h1>
  <form method="post" action="/upload_companies" enctype="multipart/form-data">
    <input type="file" name="file" accept=".csv,text/csv" required>
    <button type="submit">Upload</button>
  </form>
  <p><a href="/companies">View imported companies (JSON)</a></p>
</body>
</html>
"""


def get_uploads_dir() -> str:
    env = request.environ if has_request_context() else os.environ
    return env.get("UPLOADS_DIR", os.environ.get("UPLOADS_DIR", os.path.join(BASE_DIR, "uploads")))


def get_db_config() -> dict:
    env = request.environ if has_request_context() else os.environ
    return {
        "host": env.get("DB_HOST", os.environ.get("DB_HOST", "db")),
        "port": int(env.get("DB_PORT", os.environ.get("DB_PORT", "5432"))),
        "dbname": env.get("DB_NAME", os.environ.get("DB_NAME", "videos")),
        "user": env.get("DB_USER", os.environ.get("DB_USER", "video_user")),
        "password": env.get("DB_PASSWORD", os.environ.get("DB_PASSWORD", "video_pass")),
        "connect_timeout": int(env.get("DB_CONNECT_TIMEOUT", os.environ.get("DB_CONNECT_TIMEOUT", "10"))),
    }


def build_safe_filename(company_name: str, original_filename: str) -> str:
    ext = os.path.splitext(original_filename)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError("Unsupported video format. Allowed: .webm, .mp4")

    slug = re.sub(r"[^\w\-]+", "_", company_name.strip(), flags=re.UNICODE).strip("_")
    if not slug:
        slug = "company"

    digest = hashlib.sha256(company_name.strip().encode("utf-8")).hexdigest()[:8]
    return f"{slug}_{digest}{ext}"


def _ensure_schema(conn) -> None:
    global _schema_initialized
    if _schema_initialized:
        return
    with _schema_lock:
        if _schema_initialized:
            return
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS videos (
                    id SERIAL PRIMARY KEY,
                    company_name TEXT NOT NULL UNIQUE,
                    file_path TEXT NOT NULL,
                    video_url TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute(COMPANIES_TABLE_SQL)
        conn.commit()
        _schema_initialized = True


def get_db():
    if "db" not in g:
        conn = psycopg2.connect(**get_db_config())
        _ensure_schema(conn)
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(error=None):
    conn = g.pop("db", None)
    if conn is not None and not conn.closed:
        if error is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        conn.close()


def init_db() -> None:
    uploads_dir = get_uploads_dir()
    os.makedirs(uploads_dir, exist_ok=True)

    conn = psycopg2.connect(**get_db_config())
    try:
        _ensure_schema(conn)
    finally:
        conn.close()


def _get_csv_field(row: dict, key: str) -> str:
    if key in row and row[key] is not None:
        return str(row[key]).strip()
    for actual_k, v in row.items():
        if actual_k and actual_k.strip() == key and v is not None:
            return str(v).strip()
    return ""


@app.get("/")
def index():
    return jsonify(
        {
            "service": "video-service",
            "status": "ok",
            "endpoints": [
                "POST /upload",
                "GET /get_video_url?company_name=<name>",
                "GET /media/<filename>",
                "GET /videos",
                "GET /upload_companies",
                "POST /upload_companies",
                "GET /companies",
                "GET /companies/<company_name>",
                "GET /health",
            ],
        }
    ), 200


@app.get("/health")
def health():
    try:
        conn = get_db()
        with conn.cursor() as cur:
            cur.execute("SELECT 1;")
        return jsonify({"status": "ok", "db": "ok"}), 200
    except Exception as exc:
        app.logger.error("Health check DB failure: %s", exc)
        return jsonify({"status": "error", "db": "unavailable"}), 503


@app.post("/upload")
def upload():
    if "file" not in request.files:
        return jsonify({"error": "Missing 'file' field"}), 400

    upload_file = request.files["file"]
    if not upload_file or not upload_file.filename:
        return jsonify({"error": "Missing filename"}), 400

    company_name = request.form.get("company_name", "").strip()
    if not company_name:
        return jsonify({"error": "Missing 'company_name' field"}), 400

    try:
        filename = build_safe_filename(company_name, upload_file.filename)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    uploads_dir = get_uploads_dir()
    os.makedirs(uploads_dir, exist_ok=True)
    dest_path = os.path.abspath(os.path.join(uploads_dir, filename))
    video_url = f"{request.host_url.rstrip('/')}/media/{filename}"

    upload_file.save(dest_path)

    try:
        conn = get_db()
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO videos (company_name, file_path, video_url, created_at, updated_at)
                VALUES (%s, %s, %s, NOW(), NOW())
                ON CONFLICT (company_name) DO UPDATE SET
                    file_path = EXCLUDED.file_path,
                    video_url = EXCLUDED.video_url,
                    updated_at = NOW();
                """,
                (company_name, dest_path, video_url),
            )
        conn.commit()
    except Exception as exc:
        app.logger.error("Failed to save video metadata for %s: %s", company_name, exc)
        if os.path.exists(dest_path):
            try:
                os.remove(dest_path)
            except OSError:
                pass
        return jsonify({"error": "Database error while saving video metadata"}), 500

    return jsonify({"company_name": company_name, "video_url": video_url}), 200


@app.get("/get_video_url")
def get_video_url():
    company_name = request.args.get("company_name", "").strip()
    if not company_name:
        return jsonify({"error": "Missing 'company_name' query parameter"}), 400

    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            "SELECT company_name, video_url FROM videos WHERE company_name = %s;",
            (company_name,),
        )
        row = cur.fetchone()

    if row is None:
        return jsonify({"error": "Video not found"}), 404

    return jsonify({"company_name": row["company_name"], "video_url": row["video_url"]}), 200


@app.get("/media/<path:filename>")
def media(filename):
    return send_from_directory(get_uploads_dir(), filename)


@app.get("/videos")
def list_videos():
    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT
                id,
                company_name,
                file_path,
                video_url,
                to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_at,
                to_char(updated_at, 'YYYY-MM-DD HH24:MI:SS') AS updated_at
            FROM videos
            ORDER BY id ASC;
            """
        )
        rows = cur.fetchall()

    return jsonify([dict(row) for row in rows]), 200


@app.get("/upload_companies")
def upload_companies_form():
    return render_template_string(UPLOAD_COMPANIES_HTML), 200


@app.post("/upload_companies")
def upload_companies():
    if "file" not in request.files:
        return jsonify({"error": "Missing 'file' field"}), 400

    csv_file = request.files["file"]
    if not csv_file or not csv_file.filename:
        return jsonify({"error": "Missing filename"}), 400

    try:
        raw_bytes = csv_file.read()
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return jsonify({"error": "CSV must be UTF-8 encoded"}), 400

    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=";", quotechar='"')
    if not reader.fieldnames:
        return jsonify({"error": "CSV file is empty or missing header row"}), 400

    normalized_headers = {h.strip() for h in reader.fieldnames if h}
    if "Company Name" not in normalized_headers:
        return jsonify({"error": "CSV must contain 'Company Name' header delimited by ';'"}), 400

    rows_to_upsert = []
    for row in reader:
        company_name = _get_csv_field(row, "Company Name")
        if not company_name:
            continue
        rows_to_upsert.append(
            (
                company_name,
                _get_csv_field(row, "Language") or None,
                _get_csv_field(row, "Country") or None,
                _get_csv_field(row, "Postcode") or None,
                _get_csv_field(row, "City") or None,
                _get_csv_field(row, "Street") or None,
                _get_csv_field(row, "HouseNo") or None,
                _get_csv_field(row, "Web") or None,
            )
        )

    if not rows_to_upsert:
        return jsonify({"error": "No valid company rows found in CSV"}), 400

    imported = 0
    updated = 0
    conn = get_db()
    try:
        with conn.cursor() as cur:
            for item in rows_to_upsert:
                cur.execute(
                    """
                    INSERT INTO companies (
                        company_name, language, country, postcode,
                        city, street, house_no, web,
                        created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW(), NOW())
                    ON CONFLICT (company_name) DO UPDATE SET
                        language = EXCLUDED.language,
                        country = EXCLUDED.country,
                        postcode = EXCLUDED.postcode,
                        city = EXCLUDED.city,
                        street = EXCLUDED.street,
                        house_no = EXCLUDED.house_no,
                        web = EXCLUDED.web,
                        updated_at = NOW()
                    RETURNING (xmax = 0) AS inserted;
                    """,
                    item,
                )
                was_inserted = cur.fetchone()[0]
                if was_inserted:
                    imported += 1
                else:
                    updated += 1
        conn.commit()
    except Exception as exc:
        conn.rollback()
        app.logger.error("Failed importing companies CSV: %s", exc)
        return jsonify({"error": "Database error while importing companies"}), 500

    return jsonify(
        {
            "imported": imported,
            "updated": updated,
            "total_rows": len(rows_to_upsert),
        }
    ), 200


_COMPANY_SELECT_SQL = """
    SELECT
        id, company_name, language, country, postcode, city, street, house_no,
        web, status, impressum_url, legal_name, postal_address,
        handelsregister, vat_number, phone, email, responsible_person, raw_json,
        to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_at,
        to_char(updated_at, 'YYYY-MM-DD HH24:MI:SS') AS updated_at
    FROM companies
"""


@app.get("/companies")
def list_companies():
    status_param = request.args.get("status")
    status_filter = None
    filter_null = False
    if status_param is not None and status_param.strip() != "":
        raw_status = status_param.strip()
        if raw_status.lower() == "null":
            filter_null = True
        else:
            try:
                status_filter = int(raw_status)
            except ValueError:
                return jsonify({"error": "Invalid 'status' query parameter"}), 400

    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        if filter_null:
            cur.execute(_COMPANY_SELECT_SQL + " WHERE status IS NULL ORDER BY id ASC;")
        elif status_filter is not None:
            cur.execute(_COMPANY_SELECT_SQL + " WHERE status = %s ORDER BY id ASC;", (status_filter,))
        else:
            cur.execute(_COMPANY_SELECT_SQL + " ORDER BY id ASC;")
        rows = cur.fetchall()

    return jsonify([dict(row) for row in rows]), 200


@app.get("/companies/<path:company_name>")
def get_company(company_name: str):
    conn = get_db()
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(_COMPANY_SELECT_SQL + " WHERE company_name = %s;", (company_name,))
        row = cur.fetchone()

    if row is None:
        return jsonify({"error": "Company not found"}), 404

    return jsonify(dict(row)), 200


if __name__ == "__main__":
    init_db()
    app.run(
        host=os.environ.get("FLASK_HOST", "0.0.0.0"),
        port=int(os.environ.get("FLASK_PORT", "8000")),
        threaded=True,
    )
