import hashlib
import hmac
import json
import os
import random
import re
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from config import BOT_TOKEN, PORT

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DB_PATH = BASE_DIR / "app.db"
PRIZES = ["Сюрприз", "Бонус", "Подарок", "VIP", "Стикер", "Джекпот"]
WEIGHTS = [30, 25, 20, 10, 14, 1]
PUBLIC_URL = ""


def database():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with database() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          telegram_id INTEGER PRIMARY KEY,
          spins INTEGER NOT NULL DEFAULT 0,
          tickets INTEGER NOT NULL DEFAULT 1,
          blocked_until INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS spins(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          telegram_id INTEGER NOT NULL,
          prize TEXT NOT NULL,
          created_at INTEGER NOT NULL
        );
        """)


def validate_init_data(init_data):
    values = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    received_hash = values.pop("hash", None)
    if not received_hash:
        raise ValueError("Откройте приложение внутри Telegram")
    auth_date = int(values.get("auth_date", "0"))
    if abs(time.time() - auth_date) > 3600:
        raise ValueError("Сессия Telegram устарела")
    data_check = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        raise ValueError("Неверная подпись Telegram")
    return json.loads(values["user"])


def get_profile(user_id):
    with database() as con:
        con.execute("INSERT OR IGNORE INTO users(telegram_id) VALUES (?)", (user_id,))
        row = con.execute("SELECT * FROM users WHERE telegram_id=?", (user_id,)).fetchone()
        history = con.execute(
            "SELECT prize, created_at FROM spins WHERE telegram_id=? ORDER BY id DESC LIMIT 5", (user_id,)
        ).fetchall()
    return {
        "spins": row["spins"],
        "tickets": row["tickets"],
        "bonus": min(row["spins"] * 2, 20),
        "history": [
            {"prize": item["prize"], "created_at": time.strftime("%d.%m · %H:%M", time.localtime(item["created_at"]))}
            for item in history
        ],
    }


def spin_for(user_id):
    now = int(time.time())
    with database() as con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("INSERT OR IGNORE INTO users(telegram_id) VALUES (?)", (user_id,))
        row = con.execute("SELECT * FROM users WHERE telegram_id=?", (user_id,)).fetchone()
        if row["blocked_until"] == -1 or row["blocked_until"] > now:
            raise PermissionError("Пользователь заблокирован")
        if row["tickets"] < 1:
            raise RuntimeError("Нет доступных билетов")
        prize = random.choices(PRIZES, weights=WEIGHTS, k=1)[0]
        con.execute("UPDATE users SET tickets=tickets-1, spins=spins+1 WHERE telegram_id=?", (user_id,))
        con.execute("INSERT INTO spins(telegram_id, prize, created_at) VALUES (?,?,?)", (user_id, prize, now))
    return {"prize": prize, "segment": PRIZES.index(prize), "profile": get_profile(user_id)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def telegram_user(self):
        return validate_init_data(self.headers.get("X-Telegram-Init-Data", ""))

    def do_GET(self):
        try:
            if self.path == "/api/profile":
                user = self.telegram_user()
                return self.send_json(get_profile(int(user["id"])))
            path = "/index.html" if self.path == "/" else self.path
            if path.startswith("/static/"):
                file_path = BASE_DIR / path.lstrip("/")
            elif path == "/index.html":
                file_path = STATIC_DIR / "index.html"
            else:
                return self.send_json({"detail": "Не найдено"}, 404)
            if not file_path.is_file() or BASE_DIR not in file_path.resolve().parents:
                return self.send_json({"detail": "Не найдено"}, 404)
            content = file_path.read_bytes()
            mime = {".html": "text/html", ".css": "text/css", ".js": "application/javascript"}.get(file_path.suffix, "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        except ValueError as exc:
            self.send_json({"detail": str(exc)}, 401)
        except Exception as exc:
            self.send_json({"detail": str(exc)}, 500)

    def do_POST(self):
        try:
            if self.path != "/api/spin":
                return self.send_json({"detail": "Не найдено"}, 404)
            user = self.telegram_user()
            self.send_json(spin_for(int(user["id"])))
        except ValueError as exc:
            self.send_json({"detail": str(exc)}, 401)
        except PermissionError as exc:
            self.send_json({"detail": str(exc)}, 403)
        except RuntimeError as exc:
            self.send_json({"detail": str(exc)}, 409)
        except Exception as exc:
            self.send_json({"detail": str(exc)}, 500)


def telegram(method, payload=None, timeout=35):
    url = "https://api.telegram.org/bot" + BOT_TOKEN + "/" + method
    data = urllib.parse.urlencode(payload or {}).encode()
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=timeout) as response:
        result = json.loads(response.read())
    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Ошибка Telegram"))
    return result["result"]


def send_start(chat_id):
    keyboard = {
        "keyboard": [[{"text": "🎡 Открыть приложение", "web_app": {"url": PUBLIC_URL}}]],
        "resize_keyboard": True,
    }
    telegram("sendMessage", {
        "chat_id": chat_id,
        "text": "Нажмите кнопку ниже, чтобы открыть колесо призов.",
        "reply_markup": json.dumps(keyboard, ensure_ascii=False),
    })


def bot_loop():
    offset = 0
    print("🤖 Бот принимает сообщения")
    while True:
        try:
            updates = telegram("getUpdates", {"timeout": 25, "offset": offset}, timeout=35)
            for update in updates:
                offset = update["update_id"] + 1
                message = update.get("message", {})
                text = message.get("text", "")
                chat_id = message.get("chat", {}).get("id")
                if chat_id and (text == "/start" or text.startswith("/start ")):
                    send_start(chat_id)
        except Exception as exc:
            print("Ошибка бота:", exc)
            time.sleep(3)


def start_tunnel():
    process = subprocess.Popen(
        [
            "cloudflared", "tunnel",
            "--url", f"http://127.0.0.1:{PORT}",
            "--protocol", "http2",
            "--no-autoupdate",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    public_url = None
    for line in process.stdout:
        print(line, end="")
        match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
        if match:
            public_url = match.group(0)
        if public_url and "Registered tunnel connection" in line:
            return public_url, process
    raise RuntimeError("Cloudflare не смог подключить туннель")


def main():
    global PUBLIC_URL
    if not BOT_TOKEN or "ВСТАВЬТЕ" in BOT_TOKEN:
        raise RuntimeError("Откройте config.py и вставьте новый токен бота")
    init_db()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"🌐 Локальный сервер запущен на порту {PORT}")
    PUBLIC_URL, tunnel = start_tunnel()
    print("\n✅ ВСЁ ЗАПУЩЕНО")
    print("🌐 Адрес приложения:", PUBLIC_URL)
    print("➡️ Откройте бота и отправьте /start")
    print("⚠️ Не закрывайте Termux.\n")
    try:
        bot_loop()
    finally:
        tunnel.terminate()
        server.shutdown()


if __name__ == "__main__":
    main()
