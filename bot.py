import asyncio
import json
import os
import tempfile
from pathlib import Path

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import FSInputFile, BufferedInputFile
from dotenv import load_dotenv
import yt_dlp

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
MAX_FILE_SIZE = 50 * 1024 * 1024

# Telegram сам генерирует превью и определяет размеры только для небольших файлов.
# Для крупных роликов (те, что >10 МБ) он отдаёт в чат квадратную заглушку.
# Поэтому размеры/длительность/превью считаем сами и передаём в sendVideo явно.
THUMB_MAX_SIDE = 320  # ограничение Bot API: <= 320 px и < 200 КБ, JPEG

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


async def _run(*args: str) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(err.decode(errors="replace").strip()[:400])
    return out


async def download_video(url: str, output_dir: str) -> dict | None:
    """Скачивает видео в указанную директорию, возвращает инфо или None"""
    ydl_opts = {
        'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
        'outtmpl': os.path.join(output_dir, '%(id)s.%(ext)s'),
        'merge_output_format': 'mp4',
        'quiet': True,
        'no_warnings': True,
        'socket_timeout': 30,
        'retries': 3,
        'http_headers': {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
            'Accept-Language': 'en-us,en;q=0.9',
        },
    }

    try:
        return await asyncio.to_thread(
            lambda: yt_dlp.YoutubeDL(ydl_opts).extract_info(url, download=True)
        )
    except Exception as e:
        print(f"Download error: {e}")
        return None


def find_downloaded_file(info: dict, tmpdir: str) -> Path | None:
    """Ищет скачанный файл: сначала предсказуемое имя, потом любой файл в каталоге"""
    candidates = []
    video_id = info.get('id')
    if video_id:
        candidates.append(Path(tmpdir) / f"{video_id}.mp4")
        candidates.extend(sorted(Path(tmpdir).glob(f"{video_id}.*")))

    for path in candidates:
        if path.is_file():
            return path

    files = [p for p in Path(tmpdir).iterdir() if p.is_file()]
    return files[0] if files else None


async def probe_video(filepath: Path) -> dict | None:
    """Возвращает реальные (с учётом поворота) размеры и длительность видео"""
    try:
        raw = await _run(
            "ffprobe", "-v", "error", "-print_format", "json",
            "-select_streams", "v:0",
            "-show_entries",
            "stream=width,height,duration:stream_side_data=rotation:"
            "stream_tags=rotate:format=duration",
            str(filepath),
        )
        data = json.loads(raw)
    except Exception as e:
        print(f"ffprobe error: {e}")
        return None

    streams = data.get("streams") or []
    if not streams:
        return None

    stream = streams[0]
    width = int(stream.get("width") or 0)
    height = int(stream.get("height") or 0)
    if width <= 0 or height <= 0:
        return None

    # Телефоны пишут вертикальное видео как горизонтальные кадры + матрицу поворота
    rotation = 0
    for side_data in stream.get("side_data_list") or []:
        if "rotation" in side_data:
            try:
                rotation = int(float(side_data["rotation"]))
            except (TypeError, ValueError):
                rotation = 0
    if not rotation:
        try:
            rotation = int(float((stream.get("tags") or {}).get("rotate") or 0))
        except (TypeError, ValueError):
            rotation = 0

    if abs(rotation) % 180 == 90:
        width, height = height, width

    duration = 0.0
    for value in (stream.get("duration"), (data.get("format") or {}).get("duration")):
        try:
            duration = float(value)
            if duration > 0:
                break
        except (TypeError, ValueError):
            continue

    info = {"width": width, "height": height, "duration": int(round(duration))}
    print(f"probe: {info}, rotation={rotation}")
    return info


async def make_thumbnail(filepath: Path, out_path: Path, duration: int) -> bytes | None:
    """Кадр-превью для Telegram: JPEG, не больше 320x320 и 200 КБ"""
    timestamps = [min(max(duration * 0.1, 1.0), 5.0) if duration else 1.0, 1.0, 0.0]

    for ts in timestamps:
        try:
            await _run(
                "ffmpeg", "-v", "error", "-y",
                "-ss", f"{ts:.2f}",
                "-i", str(filepath),
                "-frames:v", "1",
                "-vf",
                f"scale={THUMB_MAX_SIDE}:{THUMB_MAX_SIDE}"
                ":force_original_aspect_ratio=decrease,"
                "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-q:v", "4",
                str(out_path),
            )
        except Exception as e:
            print(f"thumbnail error at {ts}s: {e}")
            continue

        if out_path.exists() and 0 < out_path.stat().st_size < 200 * 1024:
            return out_path.read_bytes()

    print("thumbnail: не удалось получить кадр, отправляем без превью")
    return None


async def ensure_faststart(filepath: Path) -> Path:
    """Перепаковывает mp4 с moov в начале, иначе supports_streaming бесполезен"""
    if filepath.suffix.lower() not in (".mp4", ".m4v", ".mov"):
        return filepath

    target = filepath.with_name(f"{filepath.stem}.faststart{filepath.suffix}")
    try:
        await _run(
            "ffmpeg", "-v", "error", "-y",
            "-i", str(filepath),
            "-c", "copy",
            "-movflags", "+faststart",
            str(target),
        )
        if target.exists() and target.stat().st_size > 0:
            return target
    except Exception as e:
        print(f"faststart remux error: {e}")
    if target.exists():
        target.unlink()
    return filepath


async def send_video(message: types.Message, filepath: Path) -> None:
    meta = await probe_video(filepath)
    if meta:
        filepath = await ensure_faststart(filepath)

    thumb = None
    if meta:
        thumb_path = filepath.with_name("thumb.jpg")
        thumb_bytes = await make_thumbnail(filepath, thumb_path, meta["duration"])
        if thumb_bytes:
            thumb = BufferedInputFile(thumb_bytes, filename="thumb.jpg")

    kwargs = {"supports_streaming": True}
    if meta:
        kwargs.update(
            width=meta["width"],
            height=meta["height"],
            duration=meta["duration"] or None,
        )
    if thumb:
        kwargs["thumbnail"] = thumb

    await message.answer_video(video=FSInputFile(filepath), caption=None, **kwargs)


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.answer("Привет! Отправь ссылку на видео (YouTube, Instagram, TikTok и т.д.)")


@dp.message(F.text)
async def handle_link(message: types.Message):
    url = message.text.strip()

    if not url.startswith(("http://", "https://")):
        return

    status_msg = await message.answer("⏳ Скачиваю видео...")

    with tempfile.TemporaryDirectory() as tmpdir:
        info = await download_video(url, tmpdir)

        if not info:
            await status_msg.edit_text("❌ Не удалось скачать видео. Проверь ссылку.")
            return

        filepath = find_downloaded_file(info, tmpdir)
        if not filepath:
            await status_msg.edit_text("❌ Файл не найден после скачивания.")
            return

        file_size = filepath.stat().st_size

        if file_size > MAX_FILE_SIZE:
            await status_msg.edit_text(
                f"⚠️ Видео слишком большое ({file_size // (1024*1024)} MB). "
                f"Telegram ограничивает отправку до 50 MB."
            )
            return

        try:
            await send_video(message, filepath)
            await status_msg.delete()
        except Exception as e:
            print(f"Send error: {e}")
            await status_msg.edit_text(f"❌ Ошибка отправки: {e}")


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
