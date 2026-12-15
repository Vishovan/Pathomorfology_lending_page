"""Уведомления о заявках с лендинга в Telegram.

Общий модуль для обоих способов запуска: Streamlit Cloud (`streamlit_app.py`)
и самостоятельного сервера (`server.py`). Только стандартная библиотека.

Настройки (Streamlit Secrets, .env или переменные окружения):
    TELEGRAM_BOT_TOKEN   токен бота от @BotFather
    TELEGRAM_CHAT_ID     получатели через запятую: личные id коллег и/или id группы
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# Адрес Bot API; переменная TELEGRAM_API_BASE нужна только для локальных тестов с заглушкой
API_BASE = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org")

MAX_NAME = 100
MAX_CONTACT = 200
MAX_ORG = 200
MAX_MESSAGE = 2000
MAX_PAGE = 300
TELEGRAM_LIMIT = 4000  # Telegram режет сообщения длиннее 4096 символов

MSK = timezone(timedelta(hours=3))

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_PHONE = re.compile(r"(?:\+|\b)\d[\d\s\-()]{6,}\d")
_TG_USER = re.compile(r"(?:^|\s)@[a-z0-9_]{4,}", re.IGNORECASE)
_TG_LINK = re.compile(r"t\.me/\w+", re.IGNORECASE)


def parse_chat_ids(raw: str | None) -> list[str]:
    """'111, 222;-100333' -> ['111', '222', '-100333']"""
    return [c for c in re.split(r"[\s,;]+", str(raw or "")) if c]


def clean(value: object, limit: int) -> str:
    """Строка без управляющих символов (кроме \\t и \\n), обрезанная до limit."""
    text = _CONTROL_CHARS.sub("", str(value or ""))
    return text.strip()[:limit]


def looks_like_contact(text: str) -> bool:
    """Похоже ли на телефон, почту или Telegram (@username, t.me/...)."""
    return bool(_EMAIL.search(text) or _PHONE.search(text) or _TG_USER.search(text) or _TG_LINK.search(text))


def validate_lead(data: dict) -> tuple[dict | None, str]:
    """Чистит и проверяет заявку. Возвращает (заявка, "") или (None, код ошибки)."""
    if not isinstance(data, dict):
        return None, "bad_request"
    lead = {
        "name": clean(data.get("name"), MAX_NAME),
        "contact": clean(data.get("contact"), MAX_CONTACT),
        "org": clean(data.get("org"), MAX_ORG),
        "message": clean(data.get("message"), MAX_MESSAGE),
        "page": clean(data.get("page"), MAX_PAGE),
    }
    if not lead["contact"] or not lead["message"]:
        return None, "empty"
    if not looks_like_contact(lead["contact"]):
        return None, "contact"
    return lead, ""


def build_text(lead: dict, now: datetime | None = None) -> str:
    """Текст уведомления для команды."""
    now = now or datetime.now(MSK)
    lines = ["Новая заявка с лендинга Pathology Smart Gateway", ""]
    if lead.get("name"):
        lines.append(f"Имя: {lead['name']}")
    lines.append(f"Контакт: {lead['contact']}")
    if lead.get("org"):
        lines.append(f"Организация: {lead['org']}")
    lines += ["", f"Сообщение: {lead['message']}", "", f"Время: {now.strftime('%d.%m.%Y %H:%M')} (МСК)"]
    if lead.get("page"):
        lines.append(f"Страница: {lead['page']}")
    text = "\n".join(lines)
    return text if len(text) <= TELEGRAM_LIMIT else text[: TELEGRAM_LIMIT - 1] + "…"


def _send_one(token: str, chat_id: str, text: str, api_base: str) -> tuple[bool, str]:
    url = f"{api_base.rstrip('/')}/bot{token}/sendMessage"
    # Без parse_mode: текст посетителя уходит как есть, без разметки
    payload = json.dumps({"chat_id": chat_id, "text": text, "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
            return bool(body.get("ok")), body.get("description", "")
    except urllib.error.HTTPError as e:
        try:
            return False, json.loads(e.read().decode("utf-8")).get("description", str(e))
        except Exception:
            return False, str(e)
    except Exception as e:  # сеть, таймаут
        return False, str(e)


def send_to_team(token: str, chat_ids: list[str], text: str, api_base: str = API_BASE) -> tuple[bool, str]:
    """Отправляет текст каждому получателю. Успех, если доставлено хотя бы одному.

    Второе значение — ошибки по получателям, которым не доставлено (например, не нажали Start).
    """
    if not token or not chat_ids:
        return False, "not_configured"
    delivered, errors = 0, []
    for chat_id in chat_ids:
        ok, detail = _send_one(token, chat_id, text, api_base)
        if ok:
            delivered += 1
        else:
            errors.append(f"{chat_id}: {detail}")
    return delivered > 0, "; ".join(errors)
