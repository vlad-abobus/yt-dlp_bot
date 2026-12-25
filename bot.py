"""Локальный запуск бота через long polling.

На Vercel используется вебхук (app.py, FastAPI-приложение), этот файл нужен
для запуска на компьютере/сервере: `python bot.py`.
"""
from __future__ import annotations

import asyncio

from bot_core import BOT_COMMANDS, create_bot, create_dispatcher, require_bot_token


async def main() -> None:
    require_bot_token()
    bot = create_bot()
    dp = create_dispatcher()
    try:
        await bot.set_my_commands(BOT_COMMANDS)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
