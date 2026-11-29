"""Локальний переглядач результатів STO Lead Finder.

Запуск:  python viewer.py            → відкриє браузер з таблицею лідів по містах.
Сервер слухає лише 127.0.0.1 (дані не доступні з мережі), читає CSV з папки results
і зберігає статуси роботи з лідами в data/contacts.db (CSV не змінює).
"""

import argparse
import csv
import json
import threading
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import contacts_store

HTML_PATH = Path(__file__).with_name("viewer.html")


def read_csv(path):
    # Підтримуємо і нові файли з ";", і старі з "," — визначаємо роздільник за заголовком.
    with path.open(encoding="utf-8-sig", newline="") as fp:
        header = fp.readline()
        fp.seek(0)
        delimiter = ";" if header.count(";") >= header.count(",") else ","
        return list(csv.DictReader(fp, delimiter=delimiter))


def list_result_files(results_dir):
    files = []
    for path in results_dir.glob("*.csv"):
        try:
            rows = read_csv(path)
        except (OSError, csv.Error, UnicodeDecodeError):
            continue  # пошкоджений або чужий файл — просто не показуємо
        stat = path.stat()
        files.append({"file": path.name, "city": path.stem, "rows": len(rows), "high": sum(1 for r in rows if r.get("sales_priority") == "high"), "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="minutes")})
    return sorted(files, key=lambda f: f["modified"], reverse=True)


def resolve_result_file(results_dir, name):
    # Лише ім'я файлу з results, без шляхів — захист від ../../ у запиті.
    if not name or Path(name).name != name or not name.lower().endswith(".csv"):
        return None
    path = results_dir / name
    return path if path.is_file() else None


class ViewerServer(ThreadingHTTPServer):
    # На Windows allow_reuse_address дозволяє кільком процесам зайняти один порт - тоді старі копії
    # переглядача продовжують відповідати зі старим кодом. Вимикаємо: другий запуск отримає "порт зайнятий".
    allow_reuse_address = False


def make_handler(results_dir, db_path=contacts_store.DEFAULT_DB):
    db_lock = threading.Lock()  # SQLite + потоковий сервер: записуємо по черзі

    class Handler(BaseHTTPRequestHandler):
        def host_ok(self):
            # Захист від DNS rebinding: відповідаємо лише на запити до 127.0.0.1/localhost.
            port = self.server.server_port
            return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def do_GET(self):
            if not self.host_ok():
                return self.send_json(403, {"error": "forbidden host"})
            url = urlparse(self.path)
            if url.path == "/api/contacts":
                with db_lock:
                    conn = contacts_store.connect(db_path)
                    try:
                        return self.send_json(200, {"statuses": contacts_store.STATUSES, "contacts": contacts_store.get_all(conn)})
                    finally:
                        conn.close()
            if url.path in ("/", "/index.html"):
                return self.send(200, HTML_PATH.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/api/files":
                return self.send_json(200, list_result_files(results_dir))
            if url.path == "/api/file":
                path = resolve_result_file(results_dir, parse_qs(url.query).get("name", [""])[0])
                if not path:
                    return self.send_json(404, {"error": "файл не знайдено"})
                try:
                    return self.send_json(200, {"file": path.name, "rows": read_csv(path)})
                except (OSError, csv.Error, UnicodeDecodeError) as exc:
                    return self.send_json(500, {"error": f"не вдалося прочитати CSV: {exc}"})
            self.send_json(404, {"error": "not found"})

        def do_POST(self):
            # Запис дозволено лише сторінці самого переглядача: правильний Host, Origin (якщо є) і JSON.
            # JSON змушує браузер робити CORS-preflight, на який ми не відповідаємо, — чужі сайти не зможуть писати.
            port = self.server.server_port
            origin = self.headers.get("Origin")
            if not self.host_ok() or (origin and origin not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")):
                return self.send_json(403, {"error": "forbidden"})
            if urlparse(self.path).path != "/api/contacts":
                return self.send_json(404, {"error": "not found"})
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self.send_json(415, {"error": "очікується application/json"})
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= 64_000:
                return self.send_json(400, {"error": "порожній або завеликий запит"})
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
                with db_lock:
                    conn = contacts_store.connect(db_path)
                    try:
                        record = contacts_store.update(conn, data.get("lead_id"), data.get("status"), data.get("note"), str(data.get("name", ""))[:200], str(data.get("city", ""))[:100], data.get("extra"))
                    finally:
                        conn.close()
            except (ValueError, AttributeError) as exc:
                return self.send_json(400, {"error": str(exc)})
            self.send_json(200, record)

        def send_json(self, status, data):
            self.send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def send(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass  # не засмічуємо консоль логом кожного запиту

    return Handler


def main():
    parser = argparse.ArgumentParser(description="Переглядач результатів STO Lead Finder")
    parser.add_argument("--results-dir", default="results", help="Папка з CSV (за замовчуванням results)")
    parser.add_argument("--port", type=int, default=8765, help="Порт (за замовчуванням 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Не відкривати браузер автоматично")
    parser.add_argument("--contacts-db", default=contacts_store.DEFAULT_DB, help="База статусів контактів (за замовчуванням data/contacts.db)")
    args = parser.parse_args()
    results_dir = Path(args.results_dir).resolve()
    results_dir.mkdir(parents=True, exist_ok=True)
    try:
        server = ViewerServer(("127.0.0.1", args.port), make_handler(results_dir, args.contacts_db))
    except OSError:
        raise SystemExit(f"Порт {args.port} зайнятий — можливо, переглядач уже запущено. Спробуйте --port 8766")
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Переглядач: {url}  (папка {results_dir})")
    print("Зупинити: Ctrl+C")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nЗупинено.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
