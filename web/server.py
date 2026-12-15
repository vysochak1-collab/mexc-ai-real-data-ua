#!/usr/bin/env python3
"""
Локальний веб-сервер (UA) для перегляду реальних даних і запуску бектесту на ПК.
Працює на стандартній бібліотеці Python 3.10+ без сторонніх пакетів.
"""

import datetime
import json
import os
import subprocess
import sys
import threading
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8788"))
WEB_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(WEB_DIR)
REPORTS_DIR = os.path.join(ROOT_DIR, "reports")
REPORT_JSON = os.path.join(REPORTS_DIR, "latest_report.json")

JOB_LOCK = threading.Lock()
JOB_STATE = {
    "виконується": False,
    "статус": "Очікування запуску",
    "останній_лог": "",
    "помилка": "",
}


def run_pipeline_bg(exchange: str, days: int, limit: int, deposit: float, risk: float):
    global JOB_STATE
    try:
        with JOB_LOCK:
            JOB_STATE["статус"] = f"Завантаження реальних 1H свічок ({exchange}, {limit} монет, {days} днів)..."
            JOB_STATE["помилка"] = ""

        p1 = subprocess.run(
            [
                sys.executable,
                os.path.join(ROOT_DIR, "scripts", "fetch_real_data.py"),
                "--exchange", exchange,
                "--days", str(days),
                "--limit", str(limit),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if p1.returncode != 0:
            raise RuntimeError(p1.stderr or p1.stdout or "Помилка завантаження свічок")

        with JOB_LOCK:
            JOB_STATE["статус"] = "Розрахунок чесного бектесту на завантажених свічках..."
            JOB_STATE["останній_лог"] = p1.stdout[-2500:]

        p2 = subprocess.run(
            [
                sys.executable,
                os.path.join(ROOT_DIR, "scripts", "run_backtest.py"),
                "--exchange", exchange,
                "--days", str(days),
                "--limit", str(limit),
                "--deposit", str(deposit),
                "--risk", str(risk),
                "--no-fetch",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if p2.returncode != 0:
            raise RuntimeError(p2.stderr or p2.stdout or "Помилка розрахунку бектесту")

        with JOB_LOCK:
            JOB_STATE["статус"] = "Готово! Реальний звіт оновлено."
            JOB_STATE["останній_лог"] = (p1.stdout[-1200:] + "\n" + p2.stdout[-1500:]).strip()
    except Exception as e:
        with JOB_LOCK:
            JOB_STATE["статус"] = "Помилка виконання"
            JOB_STATE["помилка"] = str(e)
    finally:
        with JOB_LOCK:
            JOB_STATE["виконується"] = False


class UaHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT_DIR, **kwargs)

    def log_message(self, fmt, *args):
        sys.stdout.write(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {fmt % args}\n")
        sys.stdout.flush()

    def send_json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "":
            self.path = "/web/index.html"
            return super().do_GET()

        if path == "/api/health":
            with JOB_LOCK:
                st = dict(JOB_STATE)
            self.send_json({"ok": True, "локальний_сервер": True, "завдання": st})
            return

        if path == "/api/report":
            if os.path.exists(REPORT_JSON):
                with open(REPORT_JSON, "r", encoding="utf-8") as f:
                    self.send_json({"ok": True, "звіт": json.load(f)})
            else:
                self.send_json({"ok": False, "повідомлення": "Звіт ще не сформовано. Запустіть завантаження даних."})
            return

        return super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/run":
            with JOB_LOCK:
                if JOB_STATE["виконується"]:
                    self.send_json({"ok": False, "помилка": "Завдання вже виконується"}, status=409)
                    return
                JOB_STATE["виконується"] = True
                JOB_STATE["статус"] = "Старт завантаження..."
                JOB_STATE["помилка"] = ""

            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            req = json.loads(body)
            ex = str(req.get("exchange", "MEXC")).upper()
            days = max(30, min(365, int(req.get("days", 365))))
            limit = max(5, min(100, int(req.get("limit", 100))))
            deposit = max(50.0, float(req.get("deposit", 1000.0)))
            risk = max(0.25, min(3.0, float(req.get("risk", 1.5))))

            t = threading.Thread(target=run_pipeline_bg, args=(ex, days, limit, deposit, risk), daemon=True)
            t.start()
            self.send_json({"ok": True, "повідомлення": "Запущено завантаження реальних даних і бектест"})
            return

        self.send_json({"ok": False, "помилка": "Невідомий маршрут"}, status=404)


def main():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), UaHandler)
    print("=" * 68)
    print("  MEXC AI — Реальні дані та чесний бектест (UA)")
    print(f"  Відкрийте у браузері: http://127.0.0.1:{PORT}")
    print("=" * 68)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nЗупинка сервера...")
        server.server_close()


if __name__ == "__main__":
    main()
