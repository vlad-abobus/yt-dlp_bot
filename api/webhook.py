import asyncio
import hmac
import json
import sys
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aiogram.types import Update  # noqa: E402

from bot_core import (  # noqa: E402
    create_bot,
    create_dispatcher,
    get_webhook_secret,
    logger,
    require_bot_token,
)

_seen_lock = threading.Lock()
_seen_order: deque[int] = deque()
_seen_set: set[int] = set()
_MAX_SEEN = 2000


def _is_duplicate_update(update_id: int | None) -> bool:
    if update_id is None:
        return False
    with _seen_lock:
        if update_id in _seen_set:
            return True
        _seen_set.add(update_id)
        _seen_order.append(update_id)
        while len(_seen_order) > _MAX_SEEN:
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


def process_update_sync(update_data: dict) -> None:
    asyncio.run(_process_update(update_data))


class handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self._send_json(
            200,
            {
                "ok": True,
                "service": "yt-dlp telegram bot webhook",
                "message": "Webhook работает. Настройка: /api/setup",
            },
        )

    def do_POST(self) -> None:  # noqa: N802
        try:
            require_bot_token()
        except Exception as exc:  # noqa: BLE001
            logger.error("BOT_TOKEN не настроен: %s", exc)
            self._send_json(500, {"ok": False, "error": "BOT_TOKEN is not configured"})
            return

        expected_secret = get_webhook_secret()
        provided_secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(provided_secret, expected_secret):
            self._send_json(401, {"ok": False, "error": "invalid secret token"})
            return

        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        if length <= 0:
            self._send_json(400, {"ok": False, "error": "empty request body"})
            return
        if length > 2 * 1024 * 1024:
            self._send_json(413, {"ok": False, "error": "request body too large"})
            return

        raw_body = self.rfile.read(length)
        try:
            update_data = json.loads(raw_body.decode("utf-8"))
        except Exception:  # noqa: BLE001
            self._send_json(400, {"ok": False, "error": "invalid json"})
            return

        if not isinstance(update_data, dict):
            self._send_json(400, {"ok": False, "error": "invalid update"})
            return

        update_id = update_data.get("update_id")
        if isinstance(update_id, int) and _is_duplicate_update(update_id):
            self._send_json(200, {"ok": True, "duplicate": True})
            return

        try:
            process_update_sync(update_data)
        except Exception:  # noqa: BLE001
            # Отвечаем 200, чтобы Telegram не повторял апдейт и не запускал
            # скачивание/отправку повторно; ошибка остаётся в логах Vercel.
            logger.exception("Failed to process update %s", update_id)

        self._send_json(200, {"ok": True})
