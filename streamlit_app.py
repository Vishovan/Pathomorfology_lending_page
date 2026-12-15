"""
Streamlit Cloud entrypoint (`streamlit_app.py`) for the Pathology Smart Gateway landing page.

Страница лендинга лежит в папке `site/` и показывается как компонент Streamlit на весь экран.
Форма «Заявка на пилот» передаёт заявку сюда, в Python, а отсюда она уходит команде
в Telegram (модуль `telegram_notify.py`). Токен бота и список получателей берутся из
Streamlit Secrets и в браузер не попадают:

    TELEGRAM_BOT_TOKEN = "..."            # токен от @BotFather
    TELEGRAM_CHAT_ID = "111111,222222"    # получатели через запятую

Live Landing URL: https://pathomorfologylendingpage-tt2c8xmphzvqxmre9lxgtp.streamlit.app
Main WSI Product: https://pathomorphology.streamlit.app
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path

try:
    import streamlit as st
    import streamlit.components.v1 as components
except ImportError:  # pragma: no cover - allows unit testing without streamlit installed
    st = None  # type: ignore[assignment]
    components = None  # type: ignore[assignment]

import telegram_notify as tg

REPO_ROOT = Path(__file__).resolve().parent
SITE_DIR = REPO_ROOT / "site"

RATE_WINDOW = 10 * 60   # секунд
SESSION_RATE_MAX = 5    # заявок с одной вкладки за окно
GLOBAL_RATE_MAX = 30    # заявок со всего сайта за окно (защита от спама в Telegram)

_global_hits: list[float] = []
_global_lock = threading.Lock()


def site_build_id(site_dir: Path = SITE_DIR) -> str:
    """Отпечаток содержимого site/. Входит в имя компонента: после каждого изменения страницы
    у компонента новый адрес, и браузер не покажет старую версию из кэша."""
    digest = hashlib.sha1()
    for path in sorted(p for p in site_dir.rglob("*") if p.is_file()):
        digest.update(path.relative_to(site_dir).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


def telegram_settings() -> tuple[str, list[str]]:
    """Токен и получатели из Streamlit Secrets, а если их нет — из переменных окружения."""
    token, chat_ids = "", ""
    if st is not None:
        try:
            token = str(st.secrets.get("TELEGRAM_BOT_TOKEN", "") or "")
            raw = st.secrets.get("TELEGRAM_CHAT_ID", "")
            chat_ids = ",".join(map(str, raw)) if isinstance(raw, (list, tuple)) else str(raw or "")
        except Exception:  # secrets.toml нет (локальный запуск без настроек)
            pass
    token = token.strip() or os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_ids = chat_ids or os.environ.get("TELEGRAM_CHAT_ID", "")
    return token, tg.parse_chat_ids(chat_ids)


def _allow(hits: list[float], limit: int, now: float) -> bool:
    """Скользящее окно: True и отметка, если лимит не исчерпан."""
    hits[:] = [t for t in hits if now - t < RATE_WINDOW]
    if len(hits) >= limit:
        return False
    hits.append(now)
    return True


def process_lead(value: object, session_hits: list[float], now: float | None = None,
                 settings=telegram_settings, sender=tg.send_to_team) -> dict:
    """Обрабатывает заявку из формы и возвращает {id, ok, error} для ответа странице."""
    now = time.time() if now is None else now
    lead_id = str(value.get("id", "")) if isinstance(value, dict) else ""
    if not lead_id:
        return {"id": "", "ok": False, "error": "bad_request"}
    if value.get("website"):  # скрытое поле-ловушка: ботам отвечаем «успех», ничего не отправляя
        return {"id": lead_id, "ok": True}
    lead, error = tg.validate_lead(value)
    if not lead:
        return {"id": lead_id, "ok": False, "error": error}
    token, chat_ids = settings()
    if not (token and chat_ids):
        return {"id": lead_id, "ok": False, "error": "not_configured"}
    if not _allow(session_hits, SESSION_RATE_MAX, now):
        return {"id": lead_id, "ok": False, "error": "rate"}
    with _global_lock:
        if not _allow(_global_hits, GLOBAL_RATE_MAX, now):
            return {"id": lead_id, "ok": False, "error": "rate"}
    ok, detail = sender(token, chat_ids, tg.build_text(lead))
    if detail:  # кому-то не доставлено: видно в логах приложения на Streamlit Cloud
        print(f"[telegram] {detail}", flush=True)
    return {"id": lead_id, "ok": ok, "error": "" if ok else "telegram"}


def main() -> None:
    if st is None or components is None:
        raise RuntimeError("Streamlit is required to run streamlit_app.py (`pip install -r requirements.txt`).")

    st.set_page_config(
        page_title="Pathology Smart Gateway — индекс Ki-67, который можно проверить",
        page_icon="🔬",
        layout="wide",
        initial_sidebar_state="collapsed",
    )

    # Страница на весь экран: прячем оформление Streamlit, iframe занимает окно и прокручивается сам
    st.markdown(
        """
        <style>
            html, body, [data-testid="stAppViewContainer"], [data-testid="stApp"], .main, section.main {
                margin: 0 !important; padding: 0 !important; background: #ffffff !important;
                overflow: hidden !important;
            }
            header[data-testid="stHeader"], footer, #MainMenu, [data-testid="stToolbar"],
            [data-testid="stDecoration"], [data-testid="stStatusWidget"] { display: none !important; }
            .block-container, [data-testid="stMainBlockContainer"], [data-testid="stVerticalBlock"],
            .element-container, [data-testid="element-container"], [data-testid="stCustomComponentV1"] {
                padding: 0 !important; margin: 0 !important; max-width: 100vw !important;
                width: 100% !important; gap: 0 !important;
            }
            iframe {
                display: block !important; border: none !important; width: 100vw !important;
                height: 100vh !important; height: 100dvh !important;
            }
        </style>
        """,
        unsafe_allow_html=True,
    )

    landing = components.declare_component(f"psg_landing_{site_build_id()}", path=str(SITE_DIR))

    state = st.session_state
    state.setdefault("lead_results", {})
    state.setdefault("lead_hits", [])

    value = landing(result=state.get("last_lead_result"), key="landing", default=None)

    # Новая заявка: отправляем один раз и перерисовываем, чтобы страница получила ответ
    if isinstance(value, dict) and value.get("id") and value["id"] not in state["lead_results"]:
        result = process_lead(value, state["lead_hits"])
        state["lead_results"][value["id"]] = result
        state["last_lead_result"] = result
        st.rerun()


if __name__ == "__main__":
    main()
