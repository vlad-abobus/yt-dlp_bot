"""Единое ASGI-приложение для Vercel (FastAPI).

Vercel Python runtime определяет FastAPI по зависимости ``fastapi`` в
``requirements.txt`` и загружает переменную ``app`` из этого файла (``app.py``
в корне проекта — стандартный entrypoint). Все запросы обслуживает одно
приложение:

* ``GET  /``            — простая страница статуса;
* ``GET  /api/webhook`` — health-check вебхука;
* ``POST /api/webhook`` — приём update'ов от Telegram;
* ``GET/POST /api/setup`` — установка вебхука и меню команд.
"""

from __future__ import annotations

import hmac
import json
import os
import threading
from collections import deque

from aiogram.types import Update
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from bot_core import (
    BOT_COMMANDS,
    BOT_TOKEN,
    create_bot,
    create_dispatcher,
    get_webhook_secret,
    logger,
    require_bot_token,
    resolve_public_base_url,
)

MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_SEEN_UPDATES = 2000

app = FastAPI(
    title="yt-dlp Telegram Bot",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

_seen_lock = threading.Lock()
_seen_order: deque[int] = deque()
_seen_set: set[int] = set()


def _json(payload: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=payload)


def _is_duplicate_update(update_id: int | None) -> bool:
    """Защита от повторной обработки одного update при ретраях Telegram."""
    if update_id is None:
        return False
    with _seen_lock:
        if update_id in _seen_set:
            return True
        _seen_set.add(update_id)
        _seen_order.append(update_id)
        while len(_seen_order) > MAX_SEEN_UPDATES:
            old = _seen_order.popleft()
            _seen_set.discard(old)
        return False


async def _process_update(update_data: dict) -> None:
    update = Update.model_validate(update_data)
    bot = create_bot()
    dp = create_dispatcher()
    try:
        await dp.feed_update(bot, update)
    finally:
        await bot.session.close()


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index() -> HTMLResponse:
    return HTMLResponse(
        """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>yt-dlp Telegram Bot</title>
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; max-width: 720px;
           margin: 40px auto; padding: 0 16px; line-height: 1.5; color: #222; }
    code { background: #f2f2f2; padding: 2px 6px; border-radius: 4px; }
    .ok { color: #0a7d32; font-weight: 600; }
    li { margin: 6px 0; }
  </style>
</head>
<body>
  <h1>yt-dlp Telegram Bot</h1>
  <p class="ok">Сервис запущен и готов принимать вебхук от Telegram.</p>
  <ul>
    <li><code>GET /api/webhook</code> — проверка статуса вебхука</li>
    <li><code>POST /api/webhook</code> — приём update'ов Telegram</li>
    <li><code>GET /api/setup</code> — установить вебхук и меню команд (один раз после деплоя)</li>
  </ul>
  <p>Откройте <a href="/api/setup">/api/setup</a>, чтобы настроить бота.</p>
</body>
</html>"""
    )


@app.get("/health", include_in_schema=False)
async def health() -> JSONResponse:
    return _json({"ok": True})


@app.get("/api/webhook")
async def webhook_health() -> JSONResponse:
    return _json(
        {
            "ok": True,
            "service": "yt-dlp telegram bot webhook",
            "message": "Webhook работает. Настройка: /api/setup",
        }
    )


@app.post("/api/webhook")
async def telegram_webhook(request: Request) -> JSONResponse:
    try:
        require_bot_token()
    except Exception as exc:  # noqa: BLE001
        logger.error("BOT_TOKEN не настроен: %s", exc)
        return _json({"ok": False, "error": "BOT_TOKEN is not configured"}, 500)

    expected_secret = get_webhook_secret()
    provided_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(
        provided_secret.encode("utf-8"), expected_secret.encode("utf-8")
    ):
        return _json({"ok": False, "error": "invalid secret token"}, 401)

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError:
            declared_length = 0
        if declared_length > MAX_BODY_BYTES:
            return _json({"ok": False, "error": "request body too large"}, 413)

    raw_body = await request.body()
    if not raw_body:
        return _json({"ok": False, "error": "empty request body"}, 400)
    if len(raw_body) > MAX_BODY_BYTES:
        return _json({"ok": False, "error": "request body too large"}, 413)

    try:
        update_data = json.loads(raw_body.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return _json({"ok": False, "error": "invalid json"}, 400)

    if not isinstance(update_data, dict):
        return _json({"ok": False, "error": "invalid update"}, 400)

    update_id = update_data.get("update_id")
    if isinstance(update_id, int) and _is_duplicate_update(update_id):
        return _json({"ok": True, "duplicate": True})

    try:
        # Обрабатываем update синхронно с ответом: Vercel держит функцию
        # активной до maxDuration (300 c), а обработка ошибок не должна
        # приводить к повторным попыткам Telegram.
        await _process_update(update_data)
    except Exception:  # noqa: BLE001
        # Отвечаем 200, чтобы Telegram не повторял апдейт и не запускал
        # скачивание/отправку повторно; ошибка остаётся в логах Vercel.
        logger.exception("Failed to process update %s", update_id)

    return _json({"ok": True})


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off"}


async def _setup_webhook(webhook_url: str, drop_pending: bool) -> dict:
    bot = create_bot()
    try:
        ok = await bot.set_webhook(
            url=webhook_url,
            secret_token=get_webhook_secret(),
            allowed_updates=["message", "callback_query"],
            drop_pending_updates=drop_pending,
        )
        await bot.set_my_commands(BOT_COMMANDS)
        info = await bot.get_webhook_info()
        return {
            "ok": bool(ok),
            "webhook_url": webhook_url,
            "commands_set": True,
            "webhook": info.model_dump(mode="json", exclude_none=True),
        }
    finally:
        await bot.session.close()


@app.api_route("/api/setup", methods=["GET", "POST"])
async def setup_webhook(request: Request) -> JSONResponse:
    query = request.query_params

    setup_key = os.getenv("SETUP_KEY", "").strip()
    if setup_key:
        provided = query.get("key", "") or request.headers.get("X-Setup-Key", "")
        if not hmac.compare_digest(provided.encode("utf-8"), setup_key.encode("utf-8")):
            return _json(
                {"ok": False, "error": "Доступ запрещён. Укажите ?key=SETUP_KEY"},
                403,
            )

    try:
        require_bot_token()
        base_url = resolve_public_base_url()
        if not base_url:
            return _json(
                {
                    "ok": False,
                    "error": (
                        "Не удалось определить адрес сайта. Задайте переменную "
                        "окружения WEBHOOK_BASE_URL (например https://my-bot.vercel.app) "
                        "и повторите."
                    ),
                },
                400,
            )

        webhook_url = f"{base_url}/api/webhook"
        drop_pending = _parse_bool(query.get("drop"), True)
        result = await _setup_webhook(webhook_url, drop_pending)
        return _json(result)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Webhook setup failed")
        message = str(exc)
        if BOT_TOKEN:
            message = message.replace(BOT_TOKEN, "***")
        return _json(
            {
                "ok": False,
                "error": "Не удалось настроить вебхук. Проверьте BOT_TOKEN и логи Vercel.",
                "details": message,
            },
            500,
        )
