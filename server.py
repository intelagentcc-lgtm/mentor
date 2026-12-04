"""Serve Mentor and its local SQLite profile API on a loopback address."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from urllib.parse import parse_qs, urlsplit
import zipfile

from chat_memory import history_page, index_turn, initialize_topics, recall

ROOT = Path(__file__).resolve().parent
SCOPES = {"student", "maya", "alex"}
FIELDS = set("""name grade goal grades activities school hours budget target
    gradeReports interests courses subjects experience notes preferredColleges constraints""".split())
ASSETS = {"/", "/index.html", "/local-ai.html", "/app.js", "/styles.css", "/profile.js", "/profile.css"}
FILE_LIMIT = 12 * 1024 * 1024
ENTRY_LIMIT = 4000
BATCH_LIMIT = 100


@contextmanager
def database(path):
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.touch(mode=0o600)
    with database(path) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS profile_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                field TEXT NOT NULL,
                value TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS profile_entries_scope ON profile_entries(scope, id);
            CREATE TABLE IF NOT EXISTS initialized_profiles (scope TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS chat_turns (
                id INTEGER PRIMARY KEY,
                fingerprint TEXT NOT NULL UNIQUE,
                recorded_at TEXT,
                exchange TEXT NOT NULL
            );
        """)
        initialize_topics(db)


def validate_entry(entry):
    if not isinstance(entry, dict) or not isinstance(entry.get("field"), str) or entry["field"] not in FIELDS:
        raise ValueError("Choose a profile field.")
    value = entry.get("value")
    if not isinstance(value, str) or not 0 < len(value.strip()) <= ENTRY_LIMIT:
        raise ValueError(f"Each entry needs 1–{ENTRY_LIMIT} characters.")
    return entry["field"], value.strip()


def storage_stats(db):
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    stats = {
        "database_bytes": page_size * db.execute("PRAGMA page_count").fetchone()[0],
        "reusable_bytes": page_size * db.execute("PRAGMA freelist_count").fetchone()[0],
    }
    try:
        stats["objects_bytes"] = dict(db.execute("""
            SELECT name, sum(pgsize) FROM dbstat
            WHERE name IN ('profile_entries', 'chat_turns', 'chat_topics', 'chat_topic_terms',
                           'chat_topics_turn', 'sqlite_autoindex_chat_topic_terms_1')
            GROUP BY name ORDER BY name
        """).fetchall())
    except sqlite3.OperationalError as error:
        if "no such table: dbstat" not in str(error):
            raise
        stats["transcript_payload_bytes"] = db.execute("""
            SELECT coalesce(sum(length(CAST(exchange AS BLOB))), 0) FROM chat_turns
        """).fetchone()[0]
        stats["topic_postings"] = db.execute("SELECT count(*) FROM chat_topics").fetchone()[0]
    return stats


def compact_storage(db):
    before = storage_stats(db)
    if before["reusable_bytes"]:
        db.execute("VACUUM")
    after = storage_stats(db)
    return {"before": before, "after": after,
            "reclaimed_bytes": before["database_bytes"] - after["database_bytes"]}


def native_text(payload, suffix):
    with tempfile.TemporaryDirectory(prefix="mentor-import-") as folder:
        path = Path(folder) / ("import" + suffix)
        path.write_bytes(payload)
        if suffix == ".doc":
            command = ["/usr/bin/textutil", "-convert", "txt", "-stdout", str(path)]
        else:
            command = ["/usr/bin/swift", str(ROOT / "profile_ocr.swift"), str(path)]
        result = subprocess.run(command, capture_output=True, timeout=120, check=False)
        if result.returncode:
            raise ValueError("Could not extract text. PDF and image imports require macOS Swift command-line tools.")
        return result.stdout.decode("utf-8")


def extract_text(filename, payload):
    suffix = Path(filename).suffix.lower()
    if suffix in {".txt", ".md", ".csv", ".tsv"}:
        return payload.decode("utf-8-sig")
    if suffix in {".pdf", ".png", ".jpg", ".jpeg", ".heic", ".tif", ".tiff", ".bmp", ".webp", ".doc"}:
        return native_text(payload, suffix)
    if suffix in {".xlsx", ".docx"}:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 40 * 1024 * 1024:
                raise ValueError("The expanded document exceeds the import size limit.")
    if suffix == ".xlsx":
        import openpyxl
        book = openpyxl.load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
        try:
            return spreadsheet_text(sheet.values for sheet in book)
        finally:
            book.close()
    if suffix == ".xls":
        import xlrd
        book = xlrd.open_workbook(file_contents=payload, on_demand=True)
        try:
            return spreadsheet_text(sheet.get_rows() for sheet in book.sheets())
        finally:
            book.release_resources()
    if suffix == ".docx":
        from docx import Document
        document = Document(io.BytesIO(payload))
        return "\n".join(
            paragraph.text if hasattr(paragraph, "text") else
            "\n".join(" | ".join(cell.text for cell in row.cells) for row in paragraph.rows)
            for paragraph in document.iter_inner_content()
        )
    raise ValueError("Choose a supported text, Word, Excel, PDF, or image file.")


def import_preview(filename, payload):
    if Path(filename).suffix.lower() != ".json":
        return text_preview(extract_text(filename, payload))

    try:
        data = json.loads(payload.decode("utf-8-sig"))
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid JSON at line {error.lineno}, column {error.colno}.") from error

    if isinstance(data, dict):
        if isinstance(data.get("myProfile"), dict):
            data = data["myProfile"]
        if isinstance(data.get("entries"), dict):
            data = data["entries"]
        entries = [
            {"field": field, "value": line}
            for field, value in data.items() if field in FIELDS
            for line in json_profile_lines(value)
        ]
        if not entries:
            raise ValueError("No supported profile fields with readable values were found.")
        if len(entries) > BATCH_LIMIT or sum(len(entry["value"]) for entry in entries) > 40000:
            raise ValueError("Split this JSON profile into smaller files before importing.")
        return {"entries": entries}
    return text_preview("\n".join(json_profile_lines(data)))


def json_profile_lines(data):
    values = data if isinstance(data, list) else [data]
    lines = []
    for value in values:
        if isinstance(value, str):
            lines.extend(line.strip() for line in value.splitlines() if line.strip())
        elif type(value) in (int, float):
            lines.append(json.dumps(value, allow_nan=False))
    return lines


def text_preview(text):
    text = text.strip()
    if not text:
        raise ValueError("No readable text was found.")
    return {"text": text[:40000], "truncated": len(text) > 40000}


def spreadsheet_text(sheets):
    lines = []
    for sheet in sheets:
        for row in sheet:
            values = [str(getattr(cell, "value", cell)) for cell in row if getattr(cell, "value", cell) not in (None, "")]
            if values:
                lines.append(" | ".join(values))
            if len(lines) >= 1000:
                return "\n".join(lines)
    return "\n".join(lines)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def allowed_host(self):
        port = self.server.server_port
        return self.headers.get("Host") in {f"localhost:{port}", f"127.0.0.1:{port}"}

    def reply(self, status, content):
        encoded = json.dumps(content).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def contents(self, limit):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= limit:
            raise ValueError("The request is empty or exceeds the import size limit.")
        return self.rfile.read(size)

    def do_GET(self):
        if self.path.startswith("/api/"):
            return self.api()
        if not self.allowed_host() or urlsplit(self.path).path not in ASSETS:
            return self.send_error(HTTPStatus.NOT_FOUND)
        super().do_GET()

    def do_HEAD(self):
        if not self.allowed_host() or urlsplit(self.path).path not in ASSETS:
            return self.send_error(HTTPStatus.NOT_FOUND)
        super().do_HEAD()

    def do_POST(self):
        self.api()

    def do_PUT(self):
        self.api()

    def do_DELETE(self):
        self.api()

    def api(self):
        if not self.allowed_host() or self.headers.get("Origin") not in {None, f"http://{self.headers.get('Host')}"}:
            return self.reply(HTTPStatus.FORBIDDEN, {"error": "Open Mentor using its local address."})
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        try:
            if url.path == "/api/chat/context" and self.command == "POST":
                return self.chat_context()
            if url.path == "/api/chat":
                return self.chat_history(params)
            if url.path == "/api/profile/import" and self.command == "POST":
                if self.headers.get("Content-Type") != "application/octet-stream":
                    raise ValueError("Invalid upload request.")
                preview = import_preview(params.get("name", [""])[0], self.contents(FILE_LIMIT))
                return self.reply(HTTPStatus.OK, preview)
            if url.path != "/api/profile":
                return self.reply(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint."})
            if self.command in {"POST", "PUT"} and self.headers.get_content_type() != "application/json":
                raise ValueError("Expected a JSON request.")
            scope = params.get("scope", [""])[0]
            if scope not in SCOPES:
                raise ValueError("Unknown profile.")
            self.change_profile(scope, params)
        except subprocess.TimeoutExpired:
            self.reply(HTTPStatus.BAD_REQUEST, {"error": "Text extraction timed out. Try a smaller file."})
        except ImportError:
            self.reply(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Install the document dependencies from requirements.txt."})
        except (ValueError, OSError, zipfile.BadZipFile) as error:
            message = str(error) if isinstance(error, ValueError) else "Could not read the file."
            self.reply(HTTPStatus.BAD_REQUEST, {"error": message[:250]})
        except sqlite3.Error:
            self.reply(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "The Mentor database is unavailable."})
        except Exception:
            self.reply(HTTPStatus.BAD_REQUEST, {"error": "Could not process the file or request."})

    def chat_context(self):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Expected a JSON request.")
        payload = json.loads(self.contents(512 * 1024))
        if not isinstance(payload, dict):
            raise ValueError("Invalid chat context request.")
        questions = payload.get("questions")
        project_id = payload.get("projectId", "")
        session_id = payload.get("sessionId", "")
        if (not isinstance(questions, list) or not 1 <= len(questions) <= 5000
                or any(not isinstance(question, str) or not question.strip() for question in questions)
                or sum(map(len, questions)) > 5000
                or any(not isinstance(value, str) or len(value) > 5000 for value in (project_id, session_id))):
            raise ValueError("Invalid chat context request.")
        with database(self.server.profile_path) as db:
            db.execute("BEGIN")
            turns = recall(db, questions, project_id, session_id)
        return self.reply(HTTPStatus.OK, {"turns": turns})

    def chat_history(self, params):
        if self.command == "POST":
            if self.headers.get_content_type() != "application/json":
                raise ValueError("Expected a JSON request.")
            turns = json.loads(self.contents(1024 * 1024))
            if not isinstance(turns, list) or not 1 <= len(turns) <= 50:
                raise ValueError("Expected 1–50 chat exchanges.")
            rows = []
            for turn in turns:
                if not isinstance(turn, dict):
                    raise ValueError("Invalid chat exchange.")
                exchange = {key: turn.get(key, "") for key in
                            ("student", "mentor", "mode", "outcome", "sessionId", "projectId", "recordedAt")}
                if any(not isinstance(value, str) or len(value) > 5000 for value in exchange.values()):
                    raise ValueError("Invalid chat exchange.")
                if not exchange["student"] or not exchange["mentor"]:
                    raise ValueError("An exchange requires a student message and mentor reply.")
                recorded_at = exchange["recordedAt"]
                if recorded_at:
                    timestamp = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
                    if timestamp.tzinfo is None:
                        raise ValueError("Chat timestamps require a timezone.")
                    exchange["recordedAt"] = timestamp.astimezone(timezone.utc).isoformat(timespec="milliseconds")
                serialized = json.dumps(exchange, sort_keys=True)
                fingerprint = hashlib.sha256(serialized.encode()).hexdigest()
                rows.append((fingerprint, exchange["recordedAt"] or None, serialized))
            with database(self.server.profile_path) as db:
                for row in rows:
                    inserted = db.execute(
                        "INSERT INTO chat_turns(fingerprint, recorded_at, exchange) VALUES (?, ?, ?) "
                        "ON CONFLICT(fingerprint) DO NOTHING", row
                    )
                    if inserted.rowcount:
                        index_turn(db, inserted.lastrowid, json.loads(row[2]))
        elif self.command == "DELETE":
            with database(self.server.profile_path) as db:
                db.execute("DELETE FROM chat_turns")
                db.execute("DELETE FROM chat_topic_terms")
        elif self.command == "GET":
            project_id = params.get("projectId", [""])[0]
            before = int(params["before"][0]) if "before" in params else None
            if len(project_id) > 5000 or (before is not None and not 0 < before < 2**63):
                raise ValueError("Invalid chat history request.")
            with database(self.server.profile_path) as db:
                db.execute("BEGIN")
                page = history_page(db, project_id, before)
            return self.reply(HTTPStatus.OK, page)
        else:
            return self.reply(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Unsupported chat request."})
        self.reply(HTTPStatus.OK, {})

    def change_profile(self, scope, params):
        missing_entry = False
        with database(self.server.profile_path) as db:
            if self.command == "POST":
                payload = json.loads(self.contents(2 * 1024 * 1024))
                if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
                    raise ValueError("Provide a list of profile entries.")
                if len(payload["entries"]) > BATCH_LIMIT or (not payload["entries"] and payload.get("seed") is not True):
                    raise ValueError("Save between 1 and 100 entries.")
                entries = [validate_entry(entry) for entry in payload["entries"]]
                initialized = db.execute("INSERT OR IGNORE INTO initialized_profiles VALUES (?)", (scope,)).rowcount
                if payload.get("seed") is not True or initialized:
                    db.executemany(
                        "INSERT INTO profile_entries(scope, field, value) VALUES (?, ?, ?)",
                        ((scope, field, value) for field, value in entries),
                    )
            elif self.command in {"PUT", "DELETE"}:
                entry_id = int(params.get("id", ["0"])[0])
                if self.command == "PUT":
                    field, value = validate_entry(json.loads(self.contents(32768)))
                    change = db.execute("UPDATE profile_entries SET field=?, value=? WHERE scope=? AND id=?",
                                        (field, value, scope, entry_id))
                else:
                    change = db.execute("DELETE FROM profile_entries WHERE scope=? AND id=?", (scope, entry_id))
                missing_entry = not change.rowcount
            entries = [dict(row) for row in db.execute(
                "SELECT id, field, value FROM profile_entries WHERE scope=? ORDER BY id", (scope,)
            )]
        if missing_entry:
            return self.reply(HTTPStatus.NOT_FOUND, {"error": "This entry no longer exists. Reload My profile."})
        self.reply(HTTPStatus.OK, {"entries": entries})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=4173)
    parser.add_argument("--database", type=Path, default=Path.home() / "Library/Application Support/College Mentor/profiles.sqlite3")
    maintenance = parser.add_mutually_exclusive_group()
    maintenance.add_argument("--storage-stats", action="store_true", help="Show SQLite storage use and exit.")
    maintenance.add_argument("--compact", action="store_true", help="Reclaim unused SQLite pages while Mentor is stopped.")
    options = parser.parse_args()
    if options.storage_stats or options.compact:
        if not options.database.is_file():
            parser.error("The Mentor database does not exist.")
        try:
            with database(options.database) as db:
                db.execute("PRAGMA busy_timeout = 0")
                report = compact_storage(db) if options.compact else storage_stats(db)
        except sqlite3.Error as error:
            parser.exit(1, f"Could not inspect or compact the Mentor database: {error}\n")
        print(json.dumps(report, indent=2))
        raise SystemExit(0)
    initialize(options.database)
    with ThreadingHTTPServer(("127.0.0.1", options.port), Handler) as server:
        server.profile_path = options.database
        print(f"Mentor is running at http://localhost:{server.server_port}", flush=True)
        server.serve_forever()
