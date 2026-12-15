"""Самостоятельный сервер лендинга (без Streamlit).

Нужен, если лендинг размещается не на Streamlit Cloud, а на своём сервере, VPS,
Render или Railway. Отдаёт страницу из папки site/ и принимает заявки из формы
(POST /api/message), пересылая их команде в Telegram. Токен бота хранится только
на сервере и в браузер не попадает.

Запуск:
    python server.py                  # http://127.0.0.1:8765
    python server.py --get-chat-id    # кто нажал Start у бота (для списка получателей)

Настройки (файл .env рядом с server.py или переменные окружения):
    TELEGRAM_BOT_TOKEN   токен от @BotFather
    TELEGRAM_CHAT_ID     кому пересылать: id через запятую
    HOST, PORT           по умолчанию 127.0.0.1 и 8765 (на сервере в интернете HOST=0.0.0.0)
    TRUST_PROXY          1 — если сервер стоит за nginx или прокси хостинга

Только стандартная библиотека Python 3.9+.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
from functools import partial
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import telegram_notify as tg

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "site"

# Что отдаём как статику: только саму страницу и её картинки
PUBLIC_FILES = {"/", "/index.html"}
PUBLIC_DIRS = ("/assets/",)

MAX_BODY = 16 * 1024   # байт в одном запросе
RATE_WINDOW = 10 * 60  # секунд
RATE_MAX = 5           # заявок с одного IP за окно


def load_env(path: Path) -> None:
    """Читает простой .env (KEY=VALUE) без внешних библиотек."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env(ROOT / ".env")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_IDS = tg.parse_chat_ids(os.environ.get("TELEGRAM_CHAT_ID"))
API_BASE = os.environ.get("TELEGRAM_API_BASE", tg.API_BASE)  # для локальных тестов
TRUST_PROXY = os.environ.get("TRUST_PROXY", "").strip() in ("1", "true", "yes")

_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()


def rate_limited(ip: str) -> bool:
    now = time.time()
    with _hits_lock:
        recent = [t for t in _hits.get(ip, []) if now - t < RATE_WINDOW]
        limited = len(recent) >= RATE_MAX
        if not limited:
            recent.append(now)
        _hits[ip] = recent
        return limited


class Handler(SimpleHTTPRequestHandler):
    server_version = "PSGLanding/1.0"

    def _is_public(self) -> bool:
        path = urlparse(self.path).path
        return path in PUBLIC_FILES or (path.startswith(PUBLIC_DIRS) and ".." not in path)

    def do_GET(self):
        if urlparse(self.path).path == "/api/health":
            return self._json(HTTPStatus.OK, {"ok": True, "telegram": bool(TOKEN and CHAT_IDS)})
        if not self._is_public():
            return self.send_error(HTTPStatus.NOT_FOUND)
        return super().do_GET()

    def do_HEAD(self):
        if not self._is_public():
            return self.send_error(HTTPStatus.NOT_FOUND)
        return super().do_HEAD()

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        # Страницу браузер перепроверяет при каждом заходе, чтобы после обновления не показывать старую
        if urlparse(self.path).path in PUBLIC_FILES:
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_POST(self):
        if urlparse(self.path).path != "/api/message":
            return self.send_error(HTTPStatus.NOT_FOUND)

        origin = self.headers.get("Origin")  # принимаем заявки только со своей страницы
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return self._json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "origin"})
        if not (TOKEN and CHAT_IDS):
            return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "not_configured"})

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "size"})
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "json"})

        if isinstance(data, dict) and data.get("website"):  # скрытое поле-ловушка для ботов
            return self._json(HTTPStatus.OK, {"ok": True})
        lead, error = tg.validate_lead(data)
        if not lead:
            return self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": error})

        ip = self.client_address[0]
        if TRUST_PROXY:  # за nginx или хостингом реальный IP приходит в заголовке
            ip = (self.headers.get("X-Forwarded-For") or ip).split(",")[0].strip()
        if rate_limited(ip):
            return self._json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": "rate"})

        ok, detail = tg.send_to_team(TOKEN, CHAT_IDS, tg.build_text(lead), API_BASE)
        if detail:  # кому-то не доставлено (например, не нажал Start у бота)
            self.log_message("Telegram: %s", detail)
        if not ok:
            return self._json(HTTPStatus.BAD_GATEWAY, {"ok": False, "error": "telegram"})
        return self._json(HTTPStatus.OK, {"ok": True})

    def _json(self, status: HTTPStatus, body: dict):
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)


def print_chat_ids() -> None:
    """Показывает id всех, кто нажал Start у бота (и групп, куда его добавили)."""
    if not TOKEN:
        sys.exit("Сначала впишите TELEGRAM_BOT_TOKEN в .env")
    with urllib.request.urlopen(f"{API_BASE.rstrip('/')}/bot{TOKEN}/getUpdates", timeout=10) as resp:
        updates = json.loads(resp.read().decode("utf-8")).get("result", [])
    seen: dict = {}
    for u in updates:
        msg = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        chat = msg.get("chat") or {}
        if chat.get("id") is None:
            continue
        if chat.get("type") == "private":
            name = " ".join(filter(None, [chat.get("first_name"), chat.get("last_name")]))
            if chat.get("username"):
                name += f" (@{chat['username']})"
        else:
            name = f"группа «{chat.get('title', '')}»"
        seen[chat["id"]] = name
    if not seen:
        print("Пока никто не писал боту. Пусть каждый получатель откроет бота и нажмёт Start, затем запустите команду снова.")
        return
    print("Кто писал боту:")
    for cid, name in seen.items():
        print(f"  {cid}    {name}")
    print("\nВпишите нужных получателей через запятую, например:")
    print("TELEGRAM_CHAT_ID=" + ",".join(str(c) for c in seen))


def main() -> None:
    if "--get-chat-id" in sys.argv:
        return print_chat_ids()
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8765"))
    httpd = ThreadingHTTPServer((host, port), partial(Handler, directory=str(SITE)))
    status = f"включена ({len(CHAT_IDS)} получ.)" if TOKEN and CHAT_IDS else "НЕ настроена (нет TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID)"
    print(f"Лендинг: http://{host}:{port}   Пересылка в Telegram: {status}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
