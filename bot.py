"""Telegram bot: YouTube va Instagram videolarini yuqori sifatda yuklab beradi."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv
from telegram import InputMediaPhoto, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import Conflict, NetworkError, TimedOut
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

DATA_DIR = Path(__file__).resolve().parent / "data"
IG_COOKIE_STORE = DATA_DIR / "instagram_cookies.json"
_ig_cookies: dict[str, str] = {}

TELEGRAM_MAX_BYTES = 49 * 1024 * 1024
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "m.youtube.com", "www.youtube.com", "music.youtube.com")
INSTAGRAM_HOSTS = ("instagram.com", "www.instagram.com", "instagr.am", "www.instagr.am")

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("video-bot")

START_TEXT = (
    "Salom! Menga havola yuboring, men videoni yoki rasmni "
    "<b>eng yuqori sifatda</b> yuklab beraman.\n\n"
    "<b>Qo'llab-quvvatlanadi:</b>\n"
    "• YouTube video / Shorts\n"
    "• Instagram Reels / post / rasm\n"
    "• Instagram story — avval <code>/cookie</code> kerak\n\n"
    "Shunchaki linkni shu yerga tashlang."
)

STORY_LOGIN_TEXT = (
    "Instagram <b>story</b> uchun login shart. Bir marta sozlang:\n\n"
    "1. Kompyuterda Chrome da <b>instagram.com</b> ga kiring.\n"
    "2. Klaviaturada <b>F12</b> bosing.\n"
    "3. <b>Application</b> → <b>Cookies</b> → <b>https://www.instagram.com</b>\n"
    "4. <code>sessionid</code> qatoridagi Value ni nusxalang.\n"
    "5. Botga yuboring:\n"
    "<code>/cookie sessionid_qiymati</code>\n\n"
    "Keyin story linkini qayta tashlang.\n"
    "Cookie xabaringizni o‘zingiz o‘chirib tashlang."
)


_ffmpeg_cache: str | None | bool = False


def ffmpeg_exe() -> str | None:
    global _ffmpeg_cache
    if _ffmpeg_cache is not False:
        return _ffmpeg_cache  # type: ignore[return-value]
    bundled = None
    try:
        import imageio_ffmpeg

        bundled = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        bundled = None
    _ffmpeg_cache = bundled or shutil.which("ffmpeg")
    return _ffmpeg_cache


def deno_exe() -> str | None:
    found = shutil.which("deno")
    if found:
        return found
    home = Path.home()
    for p in (
        home / "AppData/Local/Microsoft/WinGet/Links/deno.exe",
        home / ".deno/bin/deno.exe",
        Path("/usr/local/bin/deno"),
        Path("/usr/bin/deno"),
    ):
        if p.exists():
            return str(p)
    return None


def host_of(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def is_youtube(url: str) -> bool:
    host = host_of(url)
    return host in YOUTUBE_HOSTS or host.endswith(".youtube.com")


def is_instagram(url: str) -> bool:
    host = host_of(url)
    return host in INSTAGRAM_HOSTS or "instagram.com" in host


def is_supported(url: str) -> bool:
    return is_youtube(url) or is_instagram(url)


def normalize_url(url: str) -> str:
    parsed = urlparse(url)
    if is_instagram(url):
        return parsed._replace(query="", fragment="").geturl().rstrip("/")
    return url


def extract_urls(text: str) -> list[str]:
    found: list[str] = []
    for raw in URL_RE.findall(text or ""):
        url = normalize_url(raw.rstrip(").,;]>\"'"))
        if is_supported(url) and url not in found:
            found.append(url)
    return found


class InstagramLoginNeeded(Exception):
    pass


def load_ig_cookies() -> dict[str, str]:
    cookies: dict[str, str] = {}
    env_sid = os.getenv("INSTAGRAM_SESSIONID", "").strip()
    if env_sid:
        cookies["sessionid"] = env_sid
    if IG_COOKIE_STORE.exists():
        try:
            data = json.loads(IG_COOKIE_STORE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key, value in data.items():
                    if value:
                        cookies[str(key)] = str(value)
        except Exception:
            pass
    _ig_cookies.clear()
    _ig_cookies.update(cookies)
    return _ig_cookies


def save_ig_cookies(cookies: dict[str, str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    IG_COOKIE_STORE.write_text(json.dumps(cookies, indent=2), encoding="utf-8")
    _ig_cookies.clear()
    _ig_cookies.update(cookies)


def parse_cookie_blob(text: str) -> dict[str, str]:
    raw = text.strip()
    found: dict[str, str] = {}
    if "=" in raw or ";" in raw:
        for part in re.split(r"[;\n]+", raw):
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            key = key.strip().lower().split()[-1]
            value = value.strip().strip('"').strip("'")
            if key in {"sessionid", "ds_user_id", "csrftoken"} and value:
                found[key] = value
        return found
    if re.fullmatch(r"[A-Za-z0-9%._:-]{8,}", raw):
        return {"sessionid": raw}
    return {}


def is_instagram_story(url: str) -> bool:
    return "/stories/" in urlparse(url).path.lower()


def login_required_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "log in" in msg or "login required" in msg or "cookies-from-browser" in msg


def instagram_cookiefile(tmpdir: Path) -> str | None:
    cookies = load_ig_cookies()
    sessionid = cookies.get("sessionid")
    if not sessionid:
        return None
    lines = ["# Netscape HTTP Cookie File"]
    for name in ("sessionid", "ds_user_id", "csrftoken"):
        value = cookies.get(name)
        if value:
            lines.append(f".instagram.com\tTRUE\t/\tTRUE\t1999999999\t{name}\t{value}")
    path = tmpdir / "ig_cookies.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def ydl_base_opts(outtmpl: str, extra: dict | None = None) -> dict:
    opts: dict = {
        "outtmpl": outtmpl,
        "noplaylist": False,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "restrictfilenames": True,
        "ignoreerrors": False,
        "retries": 1,
        "fragment_retries": 3,
        "socket_timeout": 12,
        "concurrent_fragment_downloads": 16,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        },
    }
    if ffmpeg_exe():
        # To'liq exe yo'li kerak (imageio fayli ffmpeg.exe emas)
        opts["ffmpeg_location"] = ffmpeg_exe()
        opts["merge_output_format"] = "mp4"
        opts["format"] = (
            "bv*[height<=1080][vcodec^=avc1]+ba[ext=m4a]/"
            "bv*[height<=1080][ext=mp4]+ba/"
            "bv*[height<=1080]+ba/"
            "b[height<=1080][ext=mp4]/b"
        )
    else:
        opts["format"] = "b[ext=mp4]/b"
    if extra:
        opts.update(extra)
    return opts


def apply_instagram_auth(opts: dict) -> dict:
    ig_user = os.getenv("INSTAGRAM_USERNAME", "").strip()
    ig_pass = os.getenv("INSTAGRAM_PASSWORD", "").strip()
    if ig_user and ig_pass:
        opts["username"] = ig_user
        opts["password"] = ig_pass
    return opts


def collect_files(folder: Path) -> list[Path]:
    skip_ext = {".part", ".ytdl", ".json", ".txt", ".description"}
    files = [
        p
        for p in folder.rglob("*")
        if p.is_file() and p.suffix.lower() not in skip_ext and p.stat().st_size > 0
    ]
    files.sort(key=lambda p: p.name)
    return files


def probe_media(path: Path) -> dict:
    info = {"width": None, "height": None, "duration": None, "is_video": False}
    ext = path.suffix.lower()
    if ext in {".jpg", ".jpeg", ".png", ".webp"}:
        return info
    info["is_video"] = ext in {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
    if not ffmpeg_exe() or not info["is_video"]:
        return info
    cmd = ffmpeg_exe()
    try:
        result = subprocess.run(
            [
                cmd,
                "-i",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        stderr = result.stderr or ""
        dur_m = re.search(r"Duration: (\d+):(\d+):(\d+)\.(\d+)", stderr)
        if dur_m:
            h, m, s = int(dur_m.group(1)), int(dur_m.group(2)), int(dur_m.group(3))
            info["duration"] = h * 3600 + m * 60 + s
        res_m = re.search(r", (\d{2,5})x(\d{2,5})", stderr)
        if res_m:
            info["width"] = int(res_m.group(1))
            info["height"] = int(res_m.group(2))
    except Exception:
        pass
    return info


def remux_to_mp4(src: Path) -> Path:
    if src.suffix.lower() == ".mp4" or not ffmpeg_exe():
        return src
    dest = src.with_suffix(".mp4")
    try:
        subprocess.run(
            [ffmpeg_exe(), "-y", "-i", str(src), "-c", "copy", "-movflags", "+faststart", str(dest)],
            capture_output=True,
            timeout=120,
            check=True,
        )
        if dest.exists() and dest.stat().st_size > 0:
            return dest
    except Exception:
        pass
    return src


def compress_for_telegram(src: Path) -> Path | None:
    if not ffmpeg_exe():
        return None
    dest = src.with_name(src.stem + "_tg.mp4")
    for scale in ("-2:1080", "-2:720", "-2:480"):
        cmd = [
            ffmpeg_exe(),
            "-y",
            "-i",
            str(src),
            "-vf",
            f"scale={scale}:force_original_aspect_ratio=decrease",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "26",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            "-pix_fmt",
            "yuv420p",
            str(dest),
        ]
        try:
            subprocess.run(cmd, capture_output=True, timeout=300, check=True)
        except Exception:
            continue
        if dest.exists() and 0 < dest.stat().st_size <= TELEGRAM_MAX_BYTES:
            return dest
    if dest.exists():
        dest.unlink(missing_ok=True)
    return None


def walk_entries(info: dict | None):
    if not info:
        return
    if info.get("_type") == "playlist":
        for entry in info.get("entries") or []:
            yield from walk_entries(entry)
        return
    yield info


def http_save(url: str, dest: Path, referer: str) -> Path | None:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/128.0.0.0 Safari/537.36"
        ),
        "Referer": referer,
        "Accept": "*/*",
    }
    try:
        with httpx.Client(headers=headers, timeout=60, follow_redirects=True) as client:
            r = client.get(url)
            r.raise_for_status()
        data = r.content
        ctype = (r.headers.get("content-type") or "").lower()
        ext = ".bin"
        if data.startswith(b"\xff\xd8\xff") or "jpeg" in ctype:
            ext = ".jpg"
        elif data.startswith(b"\x89PNG") or "png" in ctype:
            ext = ".png"
        elif data[:4] == b"RIFF" and b"WEBP" in data[:16]:
            ext = ".webp"
        elif "mp4" in ctype or data[4:8] == b"ftyp":
            ext = ".mp4"
        dest = dest.with_suffix(ext)
        dest.write_bytes(data)
        if dest.stat().st_size > 0:
            return dest
    except Exception as exc:
        log.warning("http_save failed: %s", exc)
    return None


def merge_video_audio(video: Path, audio: Path, dest: Path) -> Path | None:
    if not ffmpeg_exe():
        return None
    cmd = [
        ffmpeg_exe(),
        "-y",
        "-i",
        str(video),
        "-i",
        str(audio),
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-shortest",
        "-movflags",
        "+faststart",
        str(dest),
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=120, check=True)
        if dest.exists() and dest.stat().st_size > 0:
            return dest
    except Exception as exc:
        log.warning("audio merge failed: %s", exc)
    return None


def _is_video_fmt(fmt: dict) -> bool:
    return fmt.get("vcodec") not in (None, "none")


def _is_audio_fmt(fmt: dict) -> bool:
    return fmt.get("acodec") not in (None, "none")


def save_instagram_entry(entry: dict, folder: Path, index: int, page_url: str) -> Path | None:
    formats = [f for f in (entry.get("formats") or []) if f.get("url")]
    muxed = [f for f in formats if _is_video_fmt(f) and _is_audio_fmt(f)]
    videos = [f for f in formats if _is_video_fmt(f)]
    audios = [f for f in formats if _is_audio_fmt(f) and not _is_video_fmt(f)]

    if videos and audios and ffmpeg_exe():
        best_v = max(videos, key=lambda f: (f.get("height") or 0, f.get("width") or 0, f.get("tbr") or 0))
        best_a = max(audios, key=lambda f: (f.get("abr") or f.get("tbr") or 0, f.get("filesize") or 0))
        vpath = http_save(best_v["url"], folder / f"ig_{index}_v", page_url)
        apath = http_save(best_a["url"], folder / f"ig_{index}_a", page_url)
        if vpath and apath:
            merged = merge_video_audio(vpath, apath, folder / f"ig_{index}.mp4")
            if merged:
                vpath.unlink(missing_ok=True)
                apath.unlink(missing_ok=True)
                return merged
        if vpath and muxed:
            best_m = max(muxed, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
            return http_save(best_m["url"], folder / f"ig_{index}", page_url)
        return vpath

    if muxed:
        best = max(muxed, key=lambda f: (f.get("height") or 0, f.get("width") or 0, f.get("tbr") or 0))
        return http_save(best["url"], folder / f"ig_{index}", page_url)

    ext = (entry.get("ext") or "").lower()
    if entry.get("url") and ext in {"mp4", "webm", "mov", "m4v"}:
        return http_save(entry["url"], folder / f"ig_{index}", page_url)

    if videos:
        best_v = max(videos, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
        return http_save(best_v["url"], folder / f"ig_{index}", page_url)

    thumbs = [t for t in (entry.get("thumbnails") or []) if t.get("url")]
    if thumbs:
        best_t = max(
            thumbs,
            key=lambda t: ((t.get("height") or 0) * (t.get("width") or 0), t.get("id") or ""),
        )
        return http_save(best_t["url"], folder / f"ig_{index}", page_url)
    if entry.get("url"):
        return http_save(entry["url"], folder / f"ig_{index}", page_url)
    return None


def instagram_direct_download(url: str, folder: Path) -> tuple[list[Path], str]:
    from yt_dlp import YoutubeDL

    folder.mkdir(parents=True, exist_ok=True)
    opts = ydl_base_opts(str(folder / "%(id)s.%(ext)s"))
    opts.pop("format", None)
    opts["ignore_no_formats_error"] = True
    opts["skip_download"] = True
    opts["writethumbnail"] = False
    cookiefile = instagram_cookiefile(folder)
    if cookiefile:
        opts["cookiefile"] = cookiefile
    apply_instagram_auth(opts)

    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    title = ""
    if info:
        title = (info.get("title") or info.get("description") or "")[:200]

    entries = list(walk_entries(info))
    files: list[Path] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(save_instagram_entry, entry, folder, i, url)
            for i, entry in enumerate(entries)
        ]
        for fut in futs:
            saved = fut.result()
            if saved:
                files.append(saved)
    files.sort(key=lambda p: p.name)
    if not title and entries:
        title = (entries[0].get("title") or "")[:200]
    return files, title


def _run_ydl(url: str, folder: Path, extra: dict | None = None) -> tuple[list[Path], str]:
    from yt_dlp import YoutubeDL

    outtmpl = str(folder / "%(id)s_%(autonumber)s.%(ext)s")
    opts = ydl_base_opts(outtmpl, extra)
    if is_youtube(url):
        opts["noplaylist"] = True
        opts["extractor_args"] = {
            "youtube": {"player_client": ["android", "web", "mweb"]},
        }
        deno = deno_exe()
        if deno:
            opts["js_runtimes"] = {"deno": {"path": deno}}
        if not ffmpeg_exe():
            opts["format"] = "b[ext=mp4]/b"
    if is_instagram(url):
        opts.pop("format", None)
        opts["ignore_no_formats_error"] = True
        opts["writethumbnail"] = True
        apply_instagram_auth(opts)

    title = ""
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if info:
            title = (info.get("title") or info.get("description") or "")[:200]
            if info.get("_type") == "playlist" and info.get("entries"):
                first = next((e for e in info["entries"] if e), None)
                if first:
                    title = (first.get("title") or title)[:200]

    files = [
        remux_to_mp4(p) if p.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"} else p
        for p in collect_files(folder)
    ]
    uniq: list[Path] = []
    seen: set[str] = set()
    for p in files:
        key = str(p.resolve())
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq, title


def instagram_strategies(folder: Path) -> list[tuple[str, dict]]:
    strategies: list[tuple[str, dict]] = [("default", {})]
    cookiefile = instagram_cookiefile(folder)
    if cookiefile:
        strategies.append(("sessionid", {"cookiefile": cookiefile}))
    return strategies


def has_instagram_login() -> bool:
    return bool(
        load_ig_cookies().get("sessionid")
        or (
            os.getenv("INSTAGRAM_USERNAME", "").strip()
            and os.getenv("INSTAGRAM_PASSWORD", "").strip()
        )
    )


def download_url(url: str, folder: Path) -> tuple[list[Path], str]:
    if is_instagram(url):
        cookiefile = instagram_cookiefile(folder)
        if is_instagram_story(url) and not has_instagram_login():
            raise InstagramLoginNeeded()
        extra = {}
        if cookiefile:
            extra["cookiefile"] = cookiefile
        try:
            files, title = _run_ydl(url, folder / "ig_auth", extra or None)
            if files:
                log.info("Instagram downloaded via yt-dlp auth")
                return files, title
        except Exception as exc:
            log.warning("Instagram auth download failed: %s", exc)
            if is_instagram_story(url) and login_required_error(exc):
                raise InstagramLoginNeeded() from exc
        try:
            files, title = instagram_direct_download(url, folder / "ig")
            if files:
                log.info("Instagram: %s ta fayl (direct)", len(files))
                return files, title
        except Exception as exc:
            log.warning("Instagram direct failed: %s", exc)
            if login_required_error(exc):
                raise InstagramLoginNeeded() from exc
        last_err: Exception | None = None
        for name, extra in instagram_strategies(folder):
            sub = folder / name
            sub.mkdir(parents=True, exist_ok=True)
            try:
                files, title = _run_ydl(url, sub, extra)
                if files:
                    log.info("Instagram downloaded via %s", name)
                    return files, title
            except Exception as exc:
                last_err = exc
                log.warning("Instagram strategy %s failed: %s", name, exc)
                if login_required_error(exc):
                    raise InstagramLoginNeeded() from exc
        if last_err:
            raise last_err
        return [], ""
    return _run_ydl(url, folder)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(START_TEXT, parse_mode=ParseMode.HTML)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start(update, context)


async def cookie_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    parts = (update.message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await update.message.reply_text(STORY_LOGIN_TEXT, parse_mode=ParseMode.HTML)
        return
    parsed = parse_cookie_blob(parts[1])
    if not parsed.get("sessionid"):
        await update.message.reply_text(
            "sessionid topilmadi. Namuna:\n<code>/cookie SIZNING_SESSIONID</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    save_ig_cookies(parsed)
    await update.message.reply_text(
        "Instagram cookie saqlandi. Endi story linkini yuboring.\n"
        "Xavfsizlik uchun /cookie xabaringizni o‘chirib tashlang."
    )


IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}


async def send_media(update: Update, path: Path, caption: str | None) -> None:
    assert update.message
    size = path.stat().st_size
    send_path = path
    if path.suffix.lower() not in IMAGE_EXT and size > TELEGRAM_MAX_BYTES:
        await update.message.reply_text(
            "Fayl Telegram limitidan katta. Sifatni biroz pasaytirib, qayta siqilyapman..."
        )
        compressed = await asyncio.to_thread(compress_for_telegram, path)
        if not compressed:
            raise RuntimeError(
                "Video Telegram limiti (50 MB) dan katta. Boshqa qisqaroq video yuboring."
            )
        send_path = compressed

    ext = send_path.suffix.lower()
    caption_kw = {"caption": caption} if caption else {}
    timeouts = {"read_timeout": 120, "write_timeout": 180, "connect_timeout": 30}

    if ext in IMAGE_EXT:
        with send_path.open("rb") as fh:
            await update.message.reply_photo(photo=fh, **caption_kw, **timeouts)
        return

    try:
        with send_path.open("rb") as fh:
            await update.message.reply_video(
                video=fh,
                supports_streaming=True,
                **timeouts,
                **caption_kw,
            )
    except Exception:
        with send_path.open("rb") as fh:
            await update.message.reply_document(
                document=fh,
                filename=send_path.name,
                **timeouts,
                **caption_kw,
            )


async def send_files(update: Update, files: list[Path], title: str) -> None:
    photos = [p for p in files if p.suffix.lower() in IMAGE_EXT]
    others = [p for p in files if p.suffix.lower() not in IMAGE_EXT]
    timeouts = {"read_timeout": 120, "write_timeout": 180, "connect_timeout": 30}

    if photos and update.message:
        for start in range(0, len(photos), 10):
            chunk = photos[start : start + 10]
            if len(chunk) == 1:
                await send_media(update, chunk[0], title if start == 0 else None)
            else:
                media = []
                for i, path in enumerate(chunk):
                    cap = title[:1024] if start == 0 and i == 0 and title else None
                    media.append(InputMediaPhoto(media=path.open("rb"), caption=cap))
                try:
                    await update.message.reply_media_group(media=media, **timeouts)
                finally:
                    for m in media:
                        try:
                            m.media.close()
                        except Exception:
                            pass

    for i, path in enumerate(others):
        caption = title[:1024] if i == 0 and title and not photos else None
        await send_media(update, path, caption)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    urls = extract_urls(update.message.text)
    if not urls:
        await update.message.reply_text(
            "YouTube yoki Instagram havolasini yuboring.\n"
            "Masalan: Reels, post, story yoki YouTube video linki."
        )
        return

    for url in urls:
        status = None
        try:
            status = await update.message.reply_text(
                "Yuklab olinmoqda...",
                read_timeout=30,
                write_timeout=30,
            )
        except TimedOut:
            log.warning("status message timed out, davom etamiz")

        async def set_status(text: str) -> None:
            if not status:
                return
            try:
                await status.edit_text(text, read_timeout=30, write_timeout=30)
            except Exception:
                pass

        try:
            await context.bot.send_chat_action(
                chat_id=update.effective_chat.id,
                action=ChatAction.UPLOAD_VIDEO,
            )
            with tempfile.TemporaryDirectory(prefix="vidbot_") as raw_tmp:
                tmp = Path(raw_tmp)
                limit = 120 if is_youtube(url) else (90 if is_instagram_story(url) else 60)
                files, title = await asyncio.wait_for(
                    asyncio.to_thread(download_url, url, tmp),
                    timeout=limit,
                )
                if not files:
                    await set_status("Fayl topilmadi. Link ochiq ekanini tekshiring.")
                    continue

                await set_status("Yuborilmoqda...")
                await send_files(update, files, title)
                if status:
                    try:
                        await status.delete()
                    except Exception:
                        pass
        except InstagramLoginNeeded:
            if status:
                try:
                    await status.delete()
                except Exception:
                    pass
            await update.message.reply_text(STORY_LOGIN_TEXT, parse_mode=ParseMode.HTML)
        except asyncio.TimeoutError:
            await set_status("Juda sekin yuklandi. Linkni qayta yuboring.")
        except Exception as exc:
            from yt_dlp.utils import DownloadError

            if isinstance(exc, DownloadError):
                log.warning("yt-dlp error for %s: %s", url, exc)
                if login_required_error(exc):
                    if status:
                        try:
                            await status.delete()
                        except Exception:
                            pass
                    await update.message.reply_text(STORY_LOGIN_TEXT, parse_mode=ParseMode.HTML)
                else:
                    await set_status(f"Yuklab bo'lmadi:\n{str(exc)[:400]}")
                continue
            log.exception("download failed")
            await set_status(f"Xatolik: {exc}")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, (TimedOut, NetworkError, Conflict)):
        log.warning("Telegram tarmoq: %s", err)
        return
    log.exception("Handler xato", exc_info=err)


async def _process_webhook_update(application: Application, update: Update) -> None:
    try:
        await application.process_update(update)
    except Exception:
        log.exception("Webhook update xato")


async def _keep_alive(hostname: str) -> None:
    """Render bepul rejimida server uxlab qolmasligi uchun."""
    url = f"https://{hostname}/health"
    while True:
        await asyncio.sleep(14 * 60)
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.get(url)
            log.info("Keep-alive ping: %s", resp.status_code)
        except Exception as exc:
            log.warning("Keep-alive ping xato: %s", exc)


async def run_webhook(application: Application, port: int, hostname: str) -> None:
    from aiohttp import web

    await application.initialize()
    await application.start()
    webhook_url = f"https://{hostname}/telegram"
    await application.bot.set_webhook(
        url=webhook_url,
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def telegram(request: web.Request) -> web.Response:
        data = await request.json()
        update = Update.de_json(data, application.bot)
        if update:
            application.create_task(_process_webhook_update(application, update))
        return web.Response(text="ok")

    aio = web.Application()
    aio.router.add_get("/", health)
    aio.router.add_get("/health", health)
    aio.router.add_post("/telegram", telegram)
    runner = web.AppRunner(aio)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    application.create_task(_keep_alive(hostname))
    log.info("Webhook: %s", webhook_url)
    try:
        await asyncio.Event().wait()
    finally:
        await application.stop()
        await application.shutdown()


def start_health_server() -> None:
    port_raw = os.getenv("PORT", "").strip()
    if not port_raw:
        return
    port = int(port_raw)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def do_HEAD(self) -> None:
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args) -> None:
            return

    threading.Thread(
        target=lambda: HTTPServer(("0.0.0.0", port), Handler).serve_forever(),
        daemon=True,
    ).start()
    log.info("Health server port %s", port)


async def on_ready(application: Application) -> None:
    log.info("Telegram bilan ulandi — /start va havolalar qabul qilinadi")
    ffmpeg = await asyncio.to_thread(ffmpeg_exe)
    if ffmpeg:
        log.info("ffmpeg: %s", ffmpeg)
    else:
        log.warning("ffmpeg topilmadi — YouTube yuqori sifat (video+audio merge) ishlamasligi mumkin")


def main() -> None:
    if not BOT_TOKEN or BOT_TOKEN.startswith("123456") or "your_telegram" in BOT_TOKEN:
        raise SystemExit(
            "BOT_TOKEN topilmadi. .env fayliga Telegram bot tokenini yozing.\n"
            "Namuna: BOT_TOKEN=123456789:AA...."
        )
    load_ig_cookies()
    if _ig_cookies.get("sessionid"):
        log.info("Instagram cookie topildi")

    port = int(os.getenv("PORT") or "0")
    hostname = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if not (port and hostname):
        start_health_server()

    while True:
        app = (
            Application.builder()
            .token(BOT_TOKEN)
            .connect_timeout(40)
            .read_timeout(60)
            .write_timeout(180)
            .pool_timeout(20)
            .get_updates_connect_timeout(40)
            .get_updates_read_timeout(40)
            .concurrent_updates(True)
            .post_init(on_ready)
            .build()
        )
        app.add_handler(CommandHandler("start", start))
        app.add_handler(CommandHandler("help", help_cmd))
        app.add_handler(CommandHandler("cookie", cookie_cmd))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
        app.add_error_handler(on_error)
        log.info("Bot ishga tushdi")
        try:
            if port and hostname:
                asyncio.run(run_webhook(app, port, hostname))
                return
            app.run_polling(
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=False,
                bootstrap_retries=-1,
                close_loop=False,
            )
            return
        except TimedOut:
            log.warning("Telegram timeout. 5 soniyadan keyin qayta ulanamiz...")
            time.sleep(5)
        except Exception:
            log.exception("Bot to'xtadi. 5 soniyadan keyin qayta...")
            time.sleep(5)


if __name__ == "__main__":
    main()
