"""
Telegram bot: Instagram/YouTube video download, plus a Gemini AI assistant.

Flow:
1. Instagram link -> bot downloads with yt-dlp, crops to square (ffmpeg,
   max 60s) and sends it back as a round video message (video note).
2. YouTube link -> bot downloads with yt-dlp and sends it back as a
   regular video.
3. Any other text -> answered by the Gemini AI assistant.

Requirements:
    pip install -r requirements.txt
    ffmpeg must be installed and available on PATH (https://ffmpeg.org/download.html)

Run:
    set BOT_TOKEN=123456:ABC-...   (Windows cmd)
    $env:BOT_TOKEN="123456:ABC-..." (PowerShell)
    python bot.py
"""

import asyncio
import logging
import os
import re
import tempfile
from pathlib import Path

import yt_dlp
from google import genai
from telegram import Update
from telegram.ext import Application, ContextTypes, MessageHandler, CommandHandler, filters

import database as db

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN")

TELEGRAM_MESSAGE_LIMIT = 4096
GEMINI_MODEL = "gemini-3.5-flash-lite"
LLM_SYSTEM_PROMPT = (
    "You are a helpful assistant embedded in a Telegram bot. "
    "Keep answers clear and reasonably concise for a chat UI."
)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

INSTAGRAM_URL_RE = re.compile(
    r"(https?://(?:www\.)?instagram\.com/[^\s]+)", re.IGNORECASE
)
YOUTUBE_URL_RE = re.compile(
    r"(https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch\?v=|shorts/)\S+|youtu\.be/\S+))",
    re.IGNORECASE,
)

MAX_VIDEO_NOTE_DURATION = 60  # seconds, Telegram's hard limit for video notes
VIDEO_NOTE_SIZE = 384  # px, square side length (Telegram allows up to 640)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Salom! Menga Instagram video (post/reel) havolasini yuborsangiz, "
        "uni yuklab olib, Telegram dumaloq video (video message) "
        "formatida qaytaraman. YouTube havolasini yuborsangiz, "
        "video sifatida yuklab beraman.\n\n"
        "Boshqa har qanday xabar yozsangiz, AI sifatida javob beraman."
    )


def download_video(url: str, dest_dir: str) -> Path:
    """Blocking call: downloads the video with yt-dlp, returns the file path."""
    outtmpl = str(Path(dest_dir) / "source.%(ext)s")
    ydl_opts = {
        "outtmpl": outtmpl,
        "format": "bestvideo[height<=720]+bestaudio/best[height<=720]/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "max_filesize": 50 * 1024 * 1024,  # 50 MB, Bot API upload limit
        # YouTube blocks plain datacenter requests asking to "sign in";
        # pretending to be the Android/iOS app client avoids that check
        # for ordinary (non age-restricted, non-private) videos.
        "extractor_args": {"youtube": {"player_client": ["android", "ios", "tv"]}},
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])

    for f in Path(dest_dir).glob("source.*"):
        if f.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov"):
            return f
    raise FileNotFoundError("Video yuklab olinmadi.")


async def to_video_note(src_path: Path, dest_dir: str) -> Path:
    """Crop to square, scale, trim to 60s, re-encode for Telegram video note."""
    out_path = Path(dest_dir) / "round.mp4"
    vf = (
        f"crop='min(iw,ih)':'min(iw,ih)',"
        f"scale={VIDEO_NOTE_SIZE}:{VIDEO_NOTE_SIZE}"
    )
    cmd = [
        "ffmpeg",
        "-y",
        "-i", str(src_path),
        "-t", str(MAX_VIDEO_NOTE_DURATION),
        "-vf", vf,
        "-c:v", "libx264",
        "-preset", "fast",
        "-crf", "23",
        "-c:a", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
        str(out_path),
    ]

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"ffmpeg xato berdi:\n{stderr.decode(errors='ignore')[-800:]}")

    return out_path


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""

    ig_match = INSTAGRAM_URL_RE.search(text)
    if ig_match:
        await handle_instagram(update, ig_match.group(1))
        return

    yt_match = YOUTUBE_URL_RE.search(text)
    if yt_match:
        await handle_youtube(update, yt_match.group(1))
        return

    await ask_gemini(update, text)


async def handle_instagram(update: Update, url: str) -> None:
    status_msg = await update.message.reply_text("Video yuklab olinmoqda...")

    with tempfile.TemporaryDirectory() as tmp_dir:
        try:
            source_path = await asyncio.to_thread(download_video, url, tmp_dir)
        except Exception as exc:
            logger.exception("Download failed")
            await status_msg.edit_text(f"Videoni yuklab bo'lmadi: {exc}")
            return

        await status_msg.edit_text("Video dumaloq formatga o'tkazilmoqda...")
        try:
            round_path = await to_video_note(source_path, tmp_dir)
        except Exception as exc:
            logger.exception("Conversion failed")
            await status_msg.edit_text(f"Videoni qayta ishlashda xatolik: {exc}")
            return

        await status_msg.edit_text("Yuborilmoqda...")
        try:
            with open(round_path, "rb") as video_file:
                await update.message.reply_video_note(video_note=video_file)
        except Exception as exc:
            logger.exception("Sending failed")
            await status_msg.edit_text(f"Yuborishda xatolik: {exc}")
            return

        await status_msg.delete()


async def handle_youtube(update: Update, url: str) -> None:
    status_msg = await update.message.reply_text("YouTube video yuklab olinmoqda...")

    with tempfile.TemporaryDirectory() as tmp_dir:
        try:
            source_path = await asyncio.to_thread(download_video, url, tmp_dir)
        except Exception as exc:
            logger.exception("Download failed")
            await status_msg.edit_text(f"Videoni yuklab bo'lmadi: {exc}")
            return

        await status_msg.edit_text("Yuborilmoqda...")
        try:
            with open(source_path, "rb") as video_file:
                await update.message.reply_video(video=video_file, supports_streaming=True)
        except Exception as exc:
            logger.exception("Sending failed")
            await status_msg.edit_text(f"Yuborishda xatolik: {exc}")
            return

        await status_msg.delete()


async def send_in_chunks(update: Update, text: str) -> None:
    for i in range(0, len(text), TELEGRAM_MESSAGE_LIMIT):
        await update.message.reply_text(text[i : i + TELEGRAM_MESSAGE_LIMIT])


async def ask_gemini(update: Update, question: str) -> None:
    if gemini_client is None:
        await update.message.reply_text(
            "GEMINI_API_KEY sozlanmagan. Avval muhit o'zgaruvchisini o'rnating."
        )
        return

    question = question.strip()
    if not question:
        return

    chat_id = update.effective_chat.id
    await db.touch_user(chat_id, update.effective_user.username if update.effective_user else None)
    history = await db.get_history(chat_id)

    status_msg = await update.message.reply_text("Javob tayyorlanmoqda...")

    contents = [{"role": role, "parts": [{"text": content}]} for role, content in history]
    contents.append({"role": "user", "parts": [{"text": question}]})

    def call_gemini() -> str:
        response = gemini_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=contents,
            config={"system_instruction": LLM_SYSTEM_PROMPT},
        )
        return response.text or ""

    try:
        answer = await asyncio.to_thread(call_gemini)
    except Exception as exc:
        logger.exception("Gemini request failed")
        await status_msg.edit_text(f"AI'ga so'rov yuborishda xatolik: {exc}")
        return

    await status_msg.delete()
    await send_in_chunks(update, answer or "Javob topilmadi.")

    await db.save_message(chat_id, "user", question)
    await db.save_message(chat_id, "model", answer or "")


async def post_init(application: Application) -> None:
    await db.init_pool()


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit(
            "BOT_TOKEN environment variable topilmadi. "
            "Avval: set BOT_TOKEN=<token> (yoki $env:BOT_TOKEN=<token> PowerShell'da)."
        )

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    logger.info("Bot ishga tushdi...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
