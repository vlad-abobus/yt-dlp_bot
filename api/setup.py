import asyncio
import json
import os
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot_core import (  # noqa: E402
    BOT_COMMANDS,
    BOT_TOKEN,
    create_bot,
    get_webhook_secret,
    logger,
    require_bot_token,
    resolve_public_base_url,
)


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
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def _handle(self) -> None:
        query = parse_qs(urlparse(self.path).query)

        setup_key = os.getenv("SETUP_KEY", "").strip()
        if setup_key:
            provided = (query.get("key") or [""])[0] or self.headers.get("X-Setup-Key", "")
            if provided != setup_key:
                self._send_json(
                    403,
                    {"ok": False, "error": "Доступ запрещён. Укажите ?key=SETUP_KEY"},
                )
                return

        try:
            require_bot_token()
            base_url = resolve_public_base_url()
            if not base_url:
                self._send_json(
                    400,
                    {
                        "ok": False,
                        "error": (
                            "Не удалось определить адрес сайта. Задайте переменную "
                            "окружения WEBHOOK_BASE_URL (например https://my-bot.vercel.app) "
                            "и повторите."
                        ),
                    },
                )
                return

            webhook_url = f"{base_url}/api/webhook"
            drop_pending = _parse_bool((query.get("drop") or [None])[0], True)
            result = asyncio.run(_setup_webhook(webhook_url, drop_pending))
            self._send_json(200, result)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Webhook setup failed")
            message = str(exc)
            if BOT_TOKEN:
                message = message.replace(BOT_TOKEN, "***")
            self._send_json(
                500,
                {
                    "ok": False,
                    "error": "Не удалось настроить вебхук. Проверьте BOT_TOKEN и логи Vercel.",
                    "details": message,
                },
            )
