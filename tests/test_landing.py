"""Тесты лендинга: страница, отправка заявок в Telegram, Streamlit-обработчик и сервер.

Запуск: python -m pytest tests/  (streamlit для тестов не нужен)
"""

import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from functools import partial
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import telegram_notify as tg  # noqa: E402


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


landing_app = _load("landing_streamlit_app", "streamlit_app.py")
HTML = (REPO_ROOT / "site" / "index.html").read_text(encoding="utf-8")

GOOD_LEAD = {"name": "Анна", "contact": "+7 999 123-45-67", "org": "Лаборатория", "message": "Хотим пилот"}


# ---------- страница ----------

def test_page_structure_and_assets():
    assert "Pathology Smart Gateway" in HTML
    assert 'id="leadForm"' in HTML and 'id="fContact"' in HTML and 'id="fMsg"' in HTML
    assert 'id="overlay"' in HTML and "const NUCLEI" in HTML  # интерактивное демо Ki-67
    for asset in ("assets/ki67-field.jpg", "assets/logo-mark.svg"):
        assert asset in HTML
        assert (REPO_ROOT / "site" / asset).is_file()


def test_page_has_no_chat_assistant_and_no_secrets():
    assert 'id="launcher"' not in HTML and "INTENTS" not in HTML
    assert "TELEGRAM_BOT_TOKEN" not in HTML and "api.telegram.org" not in HTML


def test_page_supports_streamlit_and_plain_server():
    assert "streamlitUrl" in HTML
    assert "streamlit:componentReady" in HTML
    assert "streamlit:setComponentValue" in HTML
    assert "/api/message" in HTML


# ---------- telegram_notify ----------

def test_parse_chat_ids():
    assert tg.parse_chat_ids("111, 222;-100333") == ["111", "222", "-100333"]
    assert tg.parse_chat_ids("") == []
    assert tg.parse_chat_ids(None) == []


@pytest.mark.parametrize("contact,ok", [
    ("+7 999 123-45-67", True),
    ("name@lab.ru", True),
    ("@username", True),
    ("https://t.me/someone", True),
    ("просто текст", False),
    ("123", False),
])
def test_contact_validation(contact, ok):
    assert tg.looks_like_contact(contact) is ok


def test_validate_lead_cleans_and_rejects():
    lead, err = tg.validate_lead(dict(GOOD_LEAD, message="  Привет\x00  "))
    assert err == "" and lead["message"] == "Привет"
    assert tg.validate_lead(dict(GOOD_LEAD, contact="просто текст")) == (None, "contact")
    assert tg.validate_lead(dict(GOOD_LEAD, message="")) == (None, "empty")
    assert tg.validate_lead("not a dict") == (None, "bad_request")


def test_build_text_contains_fields_and_limit():
    lead, _ = tg.validate_lead(GOOD_LEAD)
    text = tg.build_text(lead, now=datetime(2026, 12, 15, 15, 40))
    for part in ("Новая заявка", "Имя: Анна", "Контакт: +7 999 123-45-67", "Организация: Лаборатория",
                 "Сообщение: Хотим пилот", "15.12.2026 15:40"):
        assert part in text
    long_lead = dict(lead, message="x" * 5000)
    assert len(tg.build_text(long_lead)) <= tg.TELEGRAM_LIMIT


def test_send_to_team_partial_delivery(monkeypatch):
    sent = []

    def fake_send(token, chat_id, text, api_base):
        sent.append(chat_id)
        return (chat_id != "222", "" if chat_id != "222" else "Forbidden: bot can't initiate conversation")

    monkeypatch.setattr(tg, "_send_one", fake_send)
    ok, detail = tg.send_to_team("t", ["111", "222"], "hi")
    assert ok is True and sent == ["111", "222"] and "222" in detail
    assert tg.send_to_team("", ["111"], "hi") == (False, "not_configured")


# ---------- Streamlit-обработчик заявки ----------

def _process(value, hits=None, now=1000.0, configured=True):
    calls = []

    def sender(token, chat_ids, text):
        calls.append((token, chat_ids, text))
        return True, ""

    settings = (lambda: ("token", ["111", "222"])) if configured else (lambda: ("", []))
    result = landing_app.process_lead(value, hits if hits is not None else [], now=now,
                                      settings=settings, sender=sender)
    return result, calls


def test_process_lead_sends_to_all_recipients():
    landing_app._global_hits.clear()
    result, calls = _process(dict(GOOD_LEAD, id="a1"))
    assert result == {"id": "a1", "ok": True, "error": ""}
    assert calls and calls[0][1] == ["111", "222"] and "Имя: Анна" in calls[0][2]


def test_process_lead_rejects_bad_input_and_honeypot():
    landing_app._global_hits.clear()
    assert _process(dict(GOOD_LEAD, id="b1", contact="текст"))[0]["error"] == "contact"
    assert _process({"message": "x"})[0]["error"] == "bad_request"
    result, calls = _process(dict(GOOD_LEAD, id="b2", website="spam"))
    assert result["ok"] is True and calls == []  # ботам «успех», но ничего не отправлено


def test_process_lead_not_configured():
    result, calls = _process(dict(GOOD_LEAD, id="c1"), configured=False)
    assert result["error"] == "not_configured" and calls == []


def test_process_lead_rate_limit_per_session():
    landing_app._global_hits.clear()
    hits = []
    results = [_process(dict(GOOD_LEAD, id=f"r{i}"), hits=hits, now=1000.0 + i)[0] for i in range(6)]
    assert [r["ok"] for r in results] == [True] * 5 + [False]
    assert results[-1]["error"] == "rate"
    # через 10 минут снова можно
    assert _process(dict(GOOD_LEAD, id="r-later"), hits=hits, now=1000.0 + 601)[0]["ok"] is True


def test_site_build_id_changes_with_content(tmp_path):
    (tmp_path / "index.html").write_text("v1", encoding="utf-8")
    first = landing_app.site_build_id(tmp_path)
    assert first == landing_app.site_build_id(tmp_path)
    (tmp_path / "index.html").write_text("v2", encoding="utf-8")
    assert landing_app.site_build_id(tmp_path) != first


def test_streamlit_app_full_bleed_and_secrets():
    src = (REPO_ROOT / "streamlit_app.py").read_text(encoding="utf-8")
    assert "100dvh" in src
    assert "declare_component" in src and "site_build_id()" in src
    assert 'st.secrets.get("TELEGRAM_BOT_TOKEN"' in src


# ---------- самостоятельный сервер ----------

@pytest.fixture()
def live_server(monkeypatch):
    server = _load("landing_server", "server.py")
    sent = []
    monkeypatch.setattr(server, "TOKEN", "token")
    monkeypatch.setattr(server, "CHAT_IDS", ["111", "222"])
    monkeypatch.setattr(server.tg, "send_to_team", lambda token, ids, text, base=None: (sent.append((ids, text)) or (True, "")))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(server.Handler, directory=str(server.SITE)))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", sent
    httpd.shutdown()


def _post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_server_serves_only_public_files(live_server):
    base, _ = live_server
    with urllib.request.urlopen(base + "/", timeout=5) as resp:
        assert resp.status == 200 and resp.headers["Cache-Control"] == "no-cache"
    for private in ("/server.py", "/.env", "/telegram_notify.py", "/streamlit_app.py"):
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(base + private, timeout=5)
        assert err.value.code == 404


def test_server_forwards_lead(live_server):
    base, sent = live_server
    status, body = _post(base + "/api/message", GOOD_LEAD)
    assert status == 200 and body["ok"] is True
    assert sent and sent[0][0] == ["111", "222"] and "Сообщение: Хотим пилот" in sent[0][1]
    status, body = _post(base + "/api/message", dict(GOOD_LEAD, contact="текст"))
    assert status == 400 and body["error"] == "contact"
