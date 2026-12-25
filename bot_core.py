from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import ipaddress
import logging
import os
import re
import shutil
import site
import socket
import sys
import sysconfig
import tempfile
import threading
import time
import uuid
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yt_dlp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
)
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from dotenv import load_dotenv
from yt_dlp.utils import DownloadError

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()


def require_bot_token() -> str:
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения (или в .env).")
    return BOT_TOKEN


LOCAL_BOT_API_URL = os.getenv("LOCAL_BOT_API_URL", "").strip()
TELEGRAM_REQUEST_TIMEOUT = float(os.getenv("TELEGRAM_REQUEST_TIMEOUT", "180"))
GROUP_ALLOW_PLAIN_LINKS = os.getenv("GROUP_ALLOW_PLAIN_LINKS", "1").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}

ALLOWED_USERS: set[int] = {
    int(uid.strip())
    for uid in os.getenv("ALLOWED_USERS", "").split(",")
    if uid.strip().isdigit()
}

CACHE_TTL_SECONDS = 30 * 60
PROGRESS_INTERVAL_SECONDS = 2.5
MAX_CONCURRENT_DOWNLOADS = 3

URL_RE = re.compile(r"https?://[^\s<>\"']+")
TARGET_HEIGHTS = (1080, 720, 480, 360)
DOT_COMMAND_RE = re.compile(r"^\.(?:dl|link|video|download)(?:@\w+)?(?:\s|$)", re.IGNORECASE)
ALLOWED_MODES = {"best", "audio", "1080", "720", "480", "360"}


def is_valid_download_mode(mode: str) -> bool:
    if mode in ALLOWED_MODES:
        return True
    # Для роликов с максимальным качеством ниже 360p (например 240p/144p)
    return mode.isdigit() and 100 <= int(mode) <= 4320

BOT_COMMANDS = [
    BotCommand(command="start", description="Запустить бота и помощь"),
    BotCommand(command="help", description="Как пользоваться"),
    BotCommand(command="dl", description="Скачать видео по ссылке"),
]

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger(__name__)

_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)
_semaphores_lock = threading.Lock()
_ffmpeg_lock = threading.Lock()
_ffmpeg_path: Any = None
_ffmpeg_initialized = False
_deno_path: Any = None
_deno_initialized = False

# На serverless-платформах (Vercel) домашняя директория может быть только для чтения.
_TMP_BASE = tempfile.gettempdir()
_CACHE_DIR = Path(os.getenv("BOT_CACHE_DIR", os.path.join(_TMP_BASE, "ytdlp_bot_cache")))
try:
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("XDG_CACHE_HOME", str(_CACHE_DIR))
    os.environ.setdefault("DENO_DIR", str(_CACHE_DIR / "deno"))
except OSError:
    pass


@dataclass
class CachedVideo:
    url: str
    title: str
    duration: int | None
    uploader: str | None
    created_at: float
    heights: dict[int, int]  # height -> примерный размер в байтах (0 если неизвестно)


LINK_CACHE: dict[str, CachedVideo] = {}


def is_allowed_user(user_id: int | None) -> bool:
    return not ALLOWED_USERS or (user_id is not None and user_id in ALLOWED_USERS)


def get_download_semaphore() -> asyncio.Semaphore:
    """Семафор на каждый event loop (в Vercel у каждого запроса может быть свой)."""
    loop = asyncio.get_running_loop()
    with _semaphores_lock:
        sem = _semaphores.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
            _semaphores[loop] = sem
        return sem


def cleanup_cache() -> None:
    now = time.monotonic()
    expired = [k for k, v in LINK_CACHE.items() if now - v.created_at > CACHE_TTL_SECONDS]
    for k in expired:
        LINK_CACHE.pop(k, None)


def extract_url(text: str) -> str | None:
    match = URL_RE.search(text or "")
    if not match:
        return None
    return match.group(0).rstrip(".,);!?]\"'")


def extract_url_from_message(message: Message) -> str | None:
    """Достаёт ссылку из HTML-якоря сообщения (или из текста как fallback)."""
    entities = list(message.entities or []) + list(message.caption_entities or [])
    for entity in reversed(entities):
        if entity.type == "text_link" and entity.url:
            return entity.url
    return extract_url(message.text or message.caption or "")


def is_valid_public_url(url: str) -> bool:
    """Базовая защита: только http/https и не локальные/приватные адреса."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        hostname = parsed.hostname.lower()
        if hostname == "localhost":
            return False
        infos = socket.getaddrinfo(hostname, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or ip.is_multicast
            ):
                return False
        return True
    except (ValueError, socket.gaierror):
        return False


def format_duration(seconds: int | None) -> str:
    if not seconds:
        return "неизвестно"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def format_size(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    mb = num_bytes / (1024 * 1024)
    return f"~{mb:.0f} МБ" if mb >= 10 else f"~{mb:.1f} МБ"


def _make_executable(path: str) -> str:
    """Гарантирует +x на Linux; при read-only ФС копирует бинарник в /tmp."""
    if os.name == "nt":
        return path

    source = Path(path)
    try:
        mode = source.stat().st_mode
        if mode & 0o111:
            return str(source)
        os.chmod(source, mode | 0o755)
        return str(source)
    except OSError:
        target = Path(tempfile.gettempdir()) / "ytdlp_bin" / source.name
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists() or target.stat().st_size != source.stat().st_size:
                shutil.copyfile(source, target)
            os.chmod(target, 0o755)
            return str(target)
        except OSError:
            logger.exception("Не удалось сделать исполняемым %s", path)
            return path


def find_ffmpeg() -> str | None:
    global _ffmpeg_path, _ffmpeg_initialized
    if _ffmpeg_initialized:
        return _ffmpeg_path

    with _ffmpeg_lock:
        if _ffmpeg_initialized:
            return _ffmpeg_path

        path: str | None = None
        env_path = os.getenv("FFMPEG_PATH", "").strip()
        if env_path and os.path.isfile(env_path):
            path = env_path
        if not path:
            path = shutil.which("ffmpeg")
        if not path:
            try:
                import imageio_ffmpeg  # type: ignore[import-not-found]

                exe = imageio_ffmpeg.get_ffmpeg_exe()
                if exe and os.path.isfile(exe):
                    path = exe
            except Exception as exc:  # noqa: BLE001
                logger.warning("imageio-ffmpeg недоступен: %s", exc)

        _ffmpeg_path = _make_executable(path) if path else None
        _ffmpeg_initialized = True
        return _ffmpeg_path


def find_deno() -> str | None:
    global _deno_path, _deno_initialized
    if _deno_initialized:
        return _deno_path

    candidates: list[str] = []
    env_path = os.getenv("DENO_PATH", "").strip()
    if env_path:
        candidates.append(env_path)
    which = shutil.which("deno")
    if which:
        candidates.append(which)

    try:
        import deno as deno_pkg  # type: ignore[import-not-found]

        try:
            p = deno_pkg.find_deno_bin()
            if p:
                candidates.append(p)
        except Exception:  # noqa: BLE001
            pass
        pkg_file = getattr(deno_pkg, "__file__", None)
        if pkg_file:
            pkg_dir = Path(pkg_file).resolve().parent
            candidates.extend(
                [
                    str(pkg_dir.parent / "bin" / "deno"),
                    str(pkg_dir / "bin" / "deno"),
                    str(pkg_dir / "deno"),
                ]
            )
    except Exception:  # noqa: BLE001
        pass

    try:
        bases: list[str] = []
        try:
            bases.extend(site.getsitepackages())
        except Exception:  # noqa: BLE001
            pass
        try:
            bases.append(site.getusersitepackages())
        except Exception:  # noqa: BLE001
            pass
        scripts = sysconfig.get_path("scripts")
        if scripts:
            bases.append(scripts)
        if sys.prefix:
            bases.append(os.path.join(sys.prefix, "bin"))
        exe_dir = os.path.dirname(sys.executable)
        if exe_dir:
            bases.append(exe_dir)
        project_root = Path(__file__).resolve().parent
        bases.extend([str(project_root), str(project_root / "bin"), os.getcwd()])
        bases.extend(p for p in sys.path if p)
        for base in bases:
            candidates.append(os.path.join(base, "deno"))
            candidates.append(os.path.join(base, "bin", "deno"))
            candidates.append(os.path.join(base, "Scripts", "deno.exe"))
            candidates.append(os.path.join(base, "deno.exe"))
    except Exception:  # noqa: BLE001
        pass

    result: str | None = None
    for candidate in candidates:
        try:
            if candidate and os.path.isfile(candidate):
                result = _make_executable(candidate)
                break
        except OSError:
            continue
    _deno_path = result
    _deno_initialized = True
    return result


_cookies_lock = threading.Lock()
_cookie_file_cache: str | None = None
_cookie_raw_cache: str | None = None


def _normalize_cookie_data(data: bytes) -> bytes:
    """Убирает BOM и приводит переводы строк к LF: yt-dlp чувствителен к CRLF."""
    text = data.decode("utf-8-sig", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if text and not text.endswith("\n"):
        text += "\n"
    return text.encode("utf-8")


def prepare_cookies_file() -> str | None:
    """Опциональные cookies для YouTube: base64 от cookies.txt в YTDLP_COOKIES_B64."""
    global _cookie_file_cache, _cookie_raw_cache

    raw = os.getenv("YTDLP_COOKIES_B64", "").strip()
    if not raw:
        env_file = os.getenv("YTDLP_COOKIES_FILE", "").strip()
        if env_file and os.path.isfile(env_file):
            return env_file
        return None

    if raw == _cookie_raw_cache:
        return _cookie_file_cache

    with _cookies_lock:
        if raw == _cookie_raw_cache:
            return _cookie_file_cache
        try:
            data = _normalize_cookie_data(base64.b64decode(raw, validate=False))
            digest = hashlib.sha256(data).hexdigest()[:16]
            path = _CACHE_DIR / f"cookies_{digest}.txt"
            if not path.exists():
                tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
                tmp.write_bytes(data)
                os.replace(tmp, path)
            _cookie_raw_cache = raw
            _cookie_file_cache = str(path)
            return _cookie_file_cache
        except Exception:  # noqa: BLE001
            logger.warning("Не удалось декодировать YTDLP_COOKIES_B64")
            _cookie_raw_cache = raw
            _cookie_file_cache = None
            return None


def build_base_ydl_opts() -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "cachedir": False,
    }

    runtimes: dict[str, dict[str, Any]] = {}
    deno_path = find_deno()
    if deno_path:
        runtimes["deno"] = {"path": deno_path}
    node_path = shutil.which("node") or shutil.which("nodejs")
    if node_path:
        runtimes["node"] = {"path": node_path}
    if runtimes:
        opts["js_runtimes"] = runtimes

    ffmpeg_path = find_ffmpeg()
    if ffmpeg_path:
        opts["ffmpeg_location"] = ffmpeg_path

    proxy = os.getenv("YTDLP_PROXY", "").strip()
    if proxy:
        opts["proxy"] = proxy

    cookie_file = prepare_cookies_file()
    if cookie_file:
        opts["cookiefile"] = cookie_file

    return opts


def is_youtube_bot_check_error(error: object) -> bool:
    """YouTube требует вход: «Sign in to confirm you're not a bot»."""
    text = str(error).lower()
    return (
        "sign in to confirm" in text
        or "confirm you're not a bot" in text
        or "confirm you’re not a bot" in text
    )


def is_youtube_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return (
        host == "youtu.be"
        or host.endswith("youtube.com")
        or host.endswith("youtube-nocookie.com")
    )


def youtube_block_help_text() -> str:
    cookie_configured = bool(
        os.getenv("YTDLP_COOKIES_B64", "").strip()
        or os.getenv("YTDLP_COOKIES_FILE", "").strip()
    )
    proxy_configured = bool(os.getenv("YTDLP_PROXY", "").strip())

    if cookie_configured or proxy_configured:
        hints: list[str] = []
        if cookie_configured:
            hints.append(
                "обнови cookies YouTube (<code>YTDLP_COOKIES_B64</code>) — они могли устареть"
            )
        if proxy_configured:
            hints.append(
                "проверь прокси (<code>YTDLP_PROXY</code>) — он тоже может быть заблокирован"
            )
        return (
            "YouTube отклонил запрос: «Sign in to confirm you're not a bot».\n"
            "Похоже, текущий обход не сработал: "
            + " или ".join(hints)
            + ". Нужны свежие cookies или резидентный прокси."
        )

    return (
        "YouTube не пускает запросы с IP-адреса Vercel (дата-центр): "
        "«Sign in to confirm you're not a bot».\n"
        "Чтобы это исправить, добавь в переменные Vercel cookies YouTube "
        "(<code>YTDLP_COOKIES_B64</code>) или резидентный прокси "
        "(<code>YTDLP_PROXY</code>)."
    )


def estimate_heights(info: dict[str, Any]) -> dict[int, int]:
    formats = info.get("formats") or []
    video_formats = [
        f for f in formats
        if f.get("vcodec") not in (None, "none") and f.get("height")
    ]
    if not video_formats:
        return {}

    audio_formats = [
        f for f in formats
        if f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
    ]
    best_audio_size = max(
        (int(f.get("filesize") or f.get("filesize_approx") or 0) for f in audio_formats),
        default=0,
    )
    max_height = max(int(f["height"]) for f in video_formats)

    result: dict[int, int] = {}
    candidates = [h for h in TARGET_HEIGHTS if h <= max_height]
    if not candidates:
        candidates = [max_height]

    for target in candidates:
        fitting = [f for f in video_formats if int(f["height"]) <= target]
        if not fitting:
            continue
        best_v = max(
            fitting,
            key=lambda f: (
                int(f["height"]),
                1 if f.get("ext") == "mp4" else 0,
                float(f.get("tbr") or 0),
            ),
        )
        v_size = int(best_v.get("filesize") or best_v.get("filesize_approx") or 0)
        has_audio = best_v.get("acodec") not in (None, "none")
        est = v_size if (has_audio or v_size == 0) else v_size + best_audio_size
        result[target] = est

    return result


def fetch_metadata(url: str) -> CachedVideo:
    if not is_valid_public_url(url):
        raise ValueError("Некорректная или недоступная ссылка.")

    opts = build_base_ydl_opts()
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        raise ValueError("Не удалось получить данные о видео.")

    return CachedVideo(
        url=url,
        title=(info.get("title") or "Без названия").strip(),
        duration=int(info["duration"]) if info.get("duration") else None,
        uploader=(info.get("uploader") or info.get("channel") or "").strip() or None,
        created_at=time.monotonic(),
        heights=estimate_heights(info),
    )


def build_keyboard(item: CachedVideo) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    buttons: list[InlineKeyboardButton] = []

    if item.heights:
        for height, est_size in item.heights.items():
            size_str = format_size(est_size)
            label = f"🎬 {height}p" + (f" ({size_str})" if size_str else "")
            buttons.append(
                InlineKeyboardButton(text=label, callback_data=f"dl:{height}")
            )
    else:
        buttons.append(
            InlineKeyboardButton(text="🎬 Видео (лучшее)", callback_data="dl:best")
        )

    for i in range(0, len(buttons), 2):
        rows.append(buttons[i : i + 2])

    rows.append(
        [
            InlineKeyboardButton(text="🎵 Аудио (MP3)", callback_data="dl:audio"),
            InlineKeyboardButton(text="✖️ Отмена", callback_data="dl:cancel"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_meta_text(item: CachedVideo, url: str) -> str:
    lines = [f"<b>{html.escape(item.title[:200])}</b>"]
    if item.duration:
        lines.append(f"⏱ Длительность: {format_duration(item.duration)}")
    if item.uploader:
        lines.append(f"👤 Автор: {html.escape(item.uploader[:80])}")
    lines.append("")
    lines.append("Выбери формат:")
    # Ссылка-якорь нужна, чтобы кнопки работали без базы данных и после рестарта.
    safe_url = html.escape(url, quote=True)
    lines.append(f'🔗 <a href="{safe_url}">Источник</a>')
    return "\n".join(lines)


def download_media(
    url: str,
    mode: str,
    tmpdir: str,
    on_progress: Any,
) -> tuple[Path, dict[str, Any]]:
    opts = build_base_ydl_opts()
    opts["outtmpl"] = os.path.join(tmpdir, "%(id)s.%(ext)s")
    opts["progress_hooks"] = [on_progress]

    if mode == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }
        ]
    else:
        opts["merge_output_format"] = "mp4"
        if mode == "best":
            opts["format"] = (
                "bv*[vcodec^=avc1]+ba[ext=m4a]/"
                "bv*[ext=mp4]+ba[ext=m4a]/"
                "bv*+ba/b"
            )
        else:
            h = int(mode)
            # Предпочитаем H.264 + AAC в MP4 для корректного плеера в Telegram
            opts["format"] = (
                f"bv*[height<={h}][vcodec^=avc1]+ba[ext=m4a]/"
                f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/"
                f"bv*[height<={h}]+ba/b[height<={h}]/b"
            )

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)

    if not info:
        raise DownloadError("Не удалось получить данные о видео.")

    filepath: Path | None = None
    candidates: list[Path] = []
    if info.get("filepath"):
        candidates.append(Path(info["filepath"]))
    for entry in info.get("requested_downloads") or []:
        fp = entry.get("filepath") or entry.get("_filename")
        if fp:
            candidates.append(Path(fp))
    for candidate in candidates:
        if candidate.is_file():
            filepath = candidate
            break

    if filepath is None:
        files = [
            p for p in Path(tmpdir).iterdir()
            if p.is_file() and p.suffix.lower() not in {".part", ".ytdl", ".jpg", ".jpeg", ".webp", ".png"}
        ]
        if not files:
            raise FileNotFoundError("Файл не найден после скачивания.")
        if mode == "audio":
            mp3_files = [p for p in files if p.suffix.lower() == ".mp3"]
            if mp3_files:
                files = mp3_files
        filepath = max(files, key=lambda p: p.stat().st_size)

    return filepath, info


async def start_link_flow(message: Message, url: str) -> None:
    cleanup_cache()
    status_msg = await message.answer("🔎 Проверяю ссылку...")

    try:
        item = await asyncio.to_thread(fetch_metadata, url)
    except ValueError as e:
        await status_msg.edit_text(f"⚠️ {html.escape(str(e))}")
        return
    except DownloadError as e:
        logger.warning("Metadata error for %s: %s", url, e)
        if is_youtube_bot_check_error(e):
            await status_msg.edit_text("⚠️ " + youtube_block_help_text())
        else:
            await status_msg.edit_text(
                "❌ Не удалось прочитать видео (возможно, ссылка не поддерживается или ролик закрыт)."
            )
        return
    except Exception:  # noqa: BLE001
        logger.exception("Unexpected error fetching metadata for %s", url)
        await status_msg.edit_text("❌ Произошла ошибка при получении информации о видео.")
        return

    await status_msg.edit_text(
        build_meta_text(item, url),
        reply_markup=build_keyboard(item),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def cmd_start(message: Message) -> None:
    if message.from_user and message.from_user.is_bot:
        return
    if not is_allowed_user(message.from_user.id if message.from_user else None):
        return

    await message.answer(
        "Пришли ссылку на видео — подберу доступное качество или вытащу звук в MP3.\n\n"
        "<b>В группе</b> просто отправь ссылку на видео.\n"
        "Также работают <code>. https://youtu.be/...</code>, "
        "<code>/dl@имя_бота ссылка</code> и упоминание бота.\n"
        "Чтобы бот видел обычные сообщения в группе, у него должен быть выключен "
        "Privacy Mode (или он должен быть админом группы)."
    )


async def cmd_dl(message: Message, command: CommandObject) -> None:
    if message.from_user is None or message.from_user.is_bot:
        return
    if not is_allowed_user(message.from_user.id):
        return

    url = extract_url(command.args or "")
    if not url and message.reply_to_message:
        url = extract_url(
            message.reply_to_message.text or message.reply_to_message.caption or ""
        )
    if not url:
        await message.answer(
            "Пришли ссылку после команды, например:\n"
            "<code>/dl https://youtu.be/...</code>"
        )
        return
    await start_link_flow(message, url)


async def cmd_id(message: Message) -> None:
    if message.from_user is None or message.from_user.is_bot:
        return
    await message.answer(
        f"Твой ID: <code>{message.from_user.id}</code>\n"
        f"ID чата: <code>{message.chat.id}</code>"
    )


async def handle_link(message: Message, bot: Bot) -> None:
    if message.from_user is None or message.from_user.is_bot:
        return
    if not is_allowed_user(message.from_user.id):
        return

    text = message.text or message.caption or ""

    if message.chat.type == "private":
        url = extract_url(text)
        if not url:
            if text.lstrip().startswith("/"):
                return
            await message.answer("Не увидел ссылку. Просто отправь URL видео.")
            return
        await start_link_flow(message, url)
        return

    # Группа / супергруппа.
    stripped = text.lstrip()
    url: str | None = None

    if stripped.startswith("."):
        url = extract_url(stripped[1:])
        if not url:
            if DOT_COMMAND_RE.match(stripped):
                await message.answer(
                    "Пришли ссылку после точки, например:\n"
                    "<code>. https://youtu.be/...</code>"
                )
            return

    if url is None:
        me = await bot.me()
        if me.username and f"@{me.username.lower()}" in text.lower():
            url = extract_url(text)

    if url is None and message.reply_to_message and message.reply_to_message.from_user:
        if message.reply_to_message.from_user.id == bot.id:
            url = extract_url(text)

    if url is None and GROUP_ALLOW_PLAIN_LINKS:
        url = extract_url(text)

    if url is None:
        return
    await start_link_flow(message, url)


async def handle_download_choice(callback: CallbackQuery, bot: Bot) -> None:
    if not is_allowed_user(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return

    msg = callback.message
    if not isinstance(msg, Message):
        await callback.answer("Сообщение недоступно.", show_alert=True)
        return

    parts = (callback.data or "").split(":")
    if len(parts) != 2 or parts[0] != "dl":
        await callback.answer(
            "Кнопка устарела — отправь ссылку заново.", show_alert=True
        )
        return

    mode = parts[1]

    if mode == "cancel":
        await callback.answer("Отменено")
        try:
            await msg.edit_text("✖️ Отменено.")
        except TelegramBadRequest:
            pass
        return

    if not is_valid_download_mode(mode):
        await callback.answer("Неизвестный формат.", show_alert=True)
        return

    current_text = msg.text or msg.caption or ""
    if "Выбери формат:" not in current_text and current_text.startswith(
        ("⏳", "⬇️", "⚙️", "📤")
    ):
        await callback.answer("Уже скачиваю...")
        return

    url = extract_url_from_message(msg)
    if not url:
        await callback.answer(
            "Не вижу ссылку в сообщении — отправь её заново.", show_alert=True
        )
        return

    await callback.answer("Запускаю скачивание...")
    try:
        await msg.edit_text("⏳ В очереди на скачивание...")
    except TelegramBadRequest:
        pass

    loop = asyncio.get_running_loop()
    last_update = [0.0]

    async def safe_edit(text: str) -> None:
        try:
            await msg.edit_text(text)
        except TelegramBadRequest:
            pass

    def progress_hook(d: dict[str, Any]) -> None:
        status = d.get("status")
        downloaded = int(d.get("downloaded_bytes") or 0)

        if status == "downloading":
            now = time.monotonic()
            if now - last_update[0] < PROGRESS_INTERVAL_SECONDS:
                return
            last_update[0] = now

            total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
            speed = d.get("speed") or 0
            speed_str = f"{speed / (1024 * 1024):.1f} МБ/с" if speed else "—"

            if total > 0:
                pct = min(100.0, downloaded / total * 100)
                text = (
                    f"⬇️ Скачиваю: <b>{pct:.0f}%</b> "
                    f"({format_size(downloaded)} / {format_size(total)}, {speed_str})"
                )
            else:
                text = f"⬇️ Скачиваю: <b>{format_size(downloaded)}</b> ({speed_str})"

            asyncio.run_coroutine_threadsafe(safe_edit(text), loop)
        elif status == "finished":
            asyncio.run_coroutine_threadsafe(safe_edit("⚙️ Обрабатываю файл..."), loop)

    semaphore = get_download_semaphore()
    async with semaphore:
        try:
            with tempfile.TemporaryDirectory(prefix="ytdlp_") as tmpdir:
                await safe_edit("⬇️ Начинаю загрузку...")
                filepath, info = await asyncio.to_thread(
                    download_media, url, mode, tmpdir, progress_hook
                )

                size_bytes = filepath.stat().st_size
                title = (info.get("title") or "Без названия").strip()
                uploader = (info.get("uploader") or info.get("channel") or "").strip() or None
                duration = int(info["duration"]) if info.get("duration") else None

                action = (
                    ChatAction.UPLOAD_AUDIO if mode == "audio" else ChatAction.UPLOAD_VIDEO
                )
                try:
                    await bot.send_chat_action(chat_id=msg.chat.id, action=action)
                except TelegramBadRequest:
                    pass
                await safe_edit(f"📤 Отправляю в Telegram ({format_size(size_bytes)})...")

                input_file = FSInputFile(filepath)
                caption = f"<b>{html.escape(title[:900])}</b>"

                if mode == "audio":
                    await msg.answer_audio(
                        audio=input_file,
                        caption=caption,
                        title=title[:64],
                        performer=uploader[:64] if uploader else None,
                        duration=duration,
                    )
                else:
                    width = int(info.get("width") or 0) or None
                    height = int(info.get("height") or 0) or None
                    await msg.answer_video(
                        video=input_file,
                        caption=caption,
                        duration=duration,
                        width=width,
                        height=height,
                        supports_streaming=True,
                    )

                try:
                    await msg.delete()
                except TelegramBadRequest:
                    pass

        except DownloadError as e:
            logger.warning("Download error for %s: %s", url, e)
            if is_youtube_bot_check_error(e):
                await safe_edit("⚠️ " + youtube_block_help_text())
            elif is_youtube_url(url) and "403" in str(e):
                await safe_edit(
                    "⚠️ YouTube отклонил загрузку файла (HTTP 403). "
                    "Обычно это значит, что IP Vercel заблокирован или cookies не подходят — "
                    "нужны свежие cookies (<code>YTDLP_COOKIES_B64</code>) или резидентный прокси "
                    "(<code>YTDLP_PROXY</code>)."
                )
            else:
                await safe_edit(
                    "❌ Не удалось скачать этот формат. Попробуй другое качество или проверь ссылку."
                )
        except TelegramAPIError as e:
            error_text = str(e).lower()
            if (
                isinstance(e, TelegramEntityTooLarge)
                or "too large" in error_text
                or "too big" in error_text
            ):
                await safe_edit(
                    "⚠️ Файл скачан, но Telegram не принял его: для облачного Bot API "
                    "действует лимит около 50 МБ.\n"
                    "Для больших файлов нужен свой сервер <code>telegram-bot-api</code> "
                    "(переменная <code>LOCAL_BOT_API_URL</code>)."
                )
            else:
                logger.warning("Telegram API error for %s: %s", url, e)
                await safe_edit(
                    "❌ Telegram отклонил отправку файла. Попробуй другое качество или MP3."
                )
        except Exception:  # noqa: BLE001
            logger.exception("Unexpected error downloading %s", url)
            await safe_edit("❌ Ошибка при скачивании или отправке файла.")


def create_bot() -> Bot:
    token = require_bot_token()
    if LOCAL_BOT_API_URL:
        session = AiohttpSession(
            api=TelegramAPIServer.from_base(LOCAL_BOT_API_URL),
            timeout=TELEGRAM_REQUEST_TIMEOUT,
        )
    else:
        session = AiohttpSession(timeout=TELEGRAM_REQUEST_TIMEOUT)
    return Bot(
        token=token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


def build_router() -> Router:
    router = Router(name="ytdlp")
    router.message.register(cmd_start, Command("start", "help"))
    router.message.register(cmd_dl, Command("dl", "link", "video", "download"))
    router.message.register(cmd_id, Command("id"))
    router.message.register(handle_link, F.text | F.caption)
    router.callback_query.register(handle_download_choice, F.data.startswith("dl:"))
    return router


def create_dispatcher() -> Dispatcher:
    dp = Dispatcher()
    dp.include_router(build_router())
    return dp


def get_webhook_secret() -> str:
    explicit = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    if explicit:
        return explicit
    # Детерминированный секрет: не нужно вручную задавать ещё одну переменную.
    return hashlib.sha256(f"tg-webhook-secret:{BOT_TOKEN}".encode()).hexdigest()[:48]


def resolve_public_base_url() -> str:
    for var in (
        "WEBHOOK_BASE_URL",
        "VERCEL_PROJECT_PRODUCTION_URL",
        "VERCEL_URL",
        "PUBLIC_URL",
    ):
        value = os.getenv(var, "").strip()
        if value:
            if not value.startswith(("http://", "https://")):
                value = "https://" + value
            return value.rstrip("/")
    return ""
