import asyncio
import hashlib
import html
import json
import math
import os
import re
import subprocess
from pathlib import Path

from telethon import TelegramClient, utils
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.functions.upload import SaveBigFilePartRequest, SaveFilePartRequest
from telethon.tl.types import DocumentAttributeFilename, InputFile, InputFileBig

import config

_DIALOG_ENTITIES: dict[int, object] = {}
UPLOAD_WORKERS = max(1, int(os.environ.get("UPLOAD_WORKERS", "").strip() or 8))

LANG_MAP = {
    "eng": "English",
    "en": "English",
    "hin": "Hindi",
    "hi": "Hindi",
    "tam": "Tamil",
    "ta": "Tamil",
    "tel": "Telugu",
    "te": "Telugu",
    "mal": "Malayalam",
    "ml": "Malayalam",
    "kan": "Kannada",
    "kn": "Kannada",
    "jpn": "Japanese",
    "ja": "Japanese",
    "kor": "Korean",
    "ko": "Korean",
    "amh": "Amharic",
    "am": "Amharic",
    "spa": "Spanish",
    "es": "Spanish",
    "fre": "French",
    "fra": "French",
    "fr": "French",
    "ara": "Arabic",
    "ar": "Arabic",
    "rus": "Russian",
    "ru": "Russian",
    "por": "Portuguese",
    "pt": "Portuguese",
    "tur": "Turkish",
    "tr": "Turkish",
    "chi": "Chinese",
    "zho": "Chinese",
    "zh": "Chinese",
}


def sanitize_filename(raw_name: str) -> str:
    """Strips uploader @handles and release-site spam tags while preserving title, year, and quality."""
    stem, ext = os.path.splitext(raw_name.strip())
    ext = ext.lower() or ".mkv"
    cleaned = re.sub(r"(?:^|[\s._-])(?:TG[._-]*)?[@#][A-Za-z0-9_.-]+", " ", stem, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\b(?:Pahe\.in|Pahe|T4TSA\.cc|T4TSA|MoviesMod|VegaMovies|KatMovieHD|HDHub4u|"
        r"TamilMV|1TamilMV|TamilBlasters|SkyMoviesHD|YTS\.MX|YTS|RARBG|PSA)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[\[\]{}()]+", " ", cleaned)
    cleaned = re.sub(r"[\s._-]+", ".", cleaned).strip(".")
    return f"{cleaned or 'Release'}{ext}"


def _map_lang(raw_lang: str, default: str = "English") -> str:
    code = (raw_lang or "").strip().lower()[:3]
    if not code or code == "und":
        return default
    return LANG_MAP.get(code, code.upper())


def probe_video(file_path: Path) -> dict | None:
    """Validates video stream with ffprobe and extracts duration, bitrate, audio, subtitles."""
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        return None
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None

    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v_stream:
        return None

    duration = float(fmt.get("duration") or v_stream.get("duration") or 0)
    if duration < 15:
        return None

    bitrate = int(fmt.get("bit_rate") or 0) // 1000
    v_codec = (v_stream.get("codec_name") or "").lower()
    pix_fmt = (v_stream.get("pix_fmt") or "").lower()
    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)

    audios = []
    for s in streams:
        if s.get("codec_type") != "audio":
            continue
        tags = s.get("tags") or {}
        lang = _map_lang(tags.get("language") or tags.get("LANGUAGE") or "", default="Original")
        raw_codec = (s.get("codec_name") or "aac").lower()
        codec = "DDP" if "eac3" in raw_codec else raw_codec.upper()
        ch = int(s.get("channels") or 2)
        ch_lbl = "5.1 (6CH)" if ch >= 6 else "2.0"
        line = f"* {codec} {ch_lbl} — {lang}"
        if line not in audios:
            audios.append(line)

    subs = []
    for s in streams:
        if s.get("codec_type") == "subtitle":
            tags = s.get("tags") or {}
            lang = _map_lang(tags.get("language") or tags.get("LANGUAGE") or "", default="English")
            if lang not in subs:
                subs.append(lang)

    return {
        "duration": int(duration),
        "bitrate_kbps": bitrate,
        "video_codec": v_codec,
        "pix_fmt": pix_fmt,
        "width": width,
        "height": height,
        "audios": audios or ["* AAC 2.0 — Original"],
        "subtitles": subs,
    }


def make_thumbnail(file_path: Path, duration: int) -> Path | None:
    """Extracts a lightweight JPEG thumbnail (<200 KB) for Telegram."""
    thumb_path = file_path.with_suffix(".thumb.jpg")
    seek = max(5, min(int(duration * 0.12), 180))
    cmd = [
        "ffmpeg", "-y", "-ss", str(seek),
        "-i", str(file_path),
        "-vframes", "1",
        "-vf", "scale=320:-1",
        "-q:v", "5",
        str(thumb_path),
    ]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode == 0 and thumb_path.exists() and thumb_path.stat().st_size > 1000:
        return thumb_path
    return None


def build_caption(clean_name: str, meta: dict, custom_title: str = "") -> str:
    """Builds clean caption matching THE BACKROOM parser format."""
    dur = meta["duration"]
    hrs, rem = divmod(dur, 3600)
    mins = rem // 60
    dur_str = f"{hrs}hr {mins}min" if hrs else f"{mins}min"

    v_codec = meta.get("video_codec", "")
    is_10bit = "10" in meta.get("pix_fmt", "")
    tv_ok = v_codec in {"h264", "avc1"} or (v_codec in {"hevc", "h265"} and not is_10bit)

    lines = []
    if custom_title:
        lines.append(f"<b>{html.escape(custom_title)}</b>\n")
    lines.append("<b>File Name:</b>")
    lines.append(f"<code>{html.escape(clean_name)}</code>\n")
    lines.append(f"<b>Duration:</b> {dur_str}")
    if meta["bitrate_kbps"] > 0:
        lines.append(f"<b>Video Bitrate:</b> {meta['bitrate_kbps']} kbps")
    lines.append("")
    if tv_ok:
        lines.append("✅ Can be played on TV")
    if meta["subtitles"]:
        sub_lbl = ", ".join(meta["subtitles"][:4])
        lines.append(f"✅ Has {html.escape(sub_lbl)} subtitles")
    lines.append("\n<b>Audio List:</b>")
    lines.extend(html.escape(a) for a in meta["audios"][:6])

    return "\n".join(lines)[:1020]


async def create_client() -> TelegramClient:
    if not (config.TG_API_ID and config.TG_API_HASH and config.TG_SESSION):
        raise RuntimeError("Missing TG_API_ID, TG_API_HASH, or TG_SESSION secrets.")
    client = TelegramClient(StringSession(config.TG_SESSION), config.TG_API_ID, config.TG_API_HASH)
    await client.start()
    me = await client.get_me()

    _DIALOG_ENTITIES.clear()
    unique_targets = set(config.CHANNELS.values())

    def _load(dialogs) -> None:
        for d in dialogs:
            _DIALOG_ENTITIES[d.id] = getattr(d, "input_entity", None) or d.entity

    main_dialogs = await client.get_dialogs(limit=None, archived=False)
    _load(main_dialogs)
    arch_dialogs = []
    # archived dialogs are only fetched when some target channel is still missing (saves startup time)
    if not all(cid in _DIALOG_ENTITIES for cid in unique_targets):
        arch_dialogs = await client.get_dialogs(limit=None, archived=True)
        _load(arch_dialogs)
    all_dialogs = list(main_dialogs) + list(arch_dialogs)
    matched = sum(1 for cid in unique_targets if cid in _DIALOG_ENTITIES)
    print(
        f"[telegram] Logged in as @{me.username or me.id} | "
        f"Loaded {len(all_dialogs)} dialogs ({len(arch_dialogs)} archived) | "
        f"Matched {matched}/{len(unique_targets)} configured channels"
    )
    return client


async def resolve_target_entity(client: TelegramClient, channel_id: int):
    if channel_id in _DIALOG_ENTITIES:
        return _DIALOG_ENTITIES[channel_id]
    try:
        return await client.get_input_entity(channel_id)
    except ValueError as exc:
        sample_channels = [cid for cid in _DIALOG_ENTITIES if str(cid).startswith("-100")][:15]
        raise RuntimeError(
            f"Channel {channel_id} is not accessible by this TG_SESSION account. "
            f"Join the channel as an Admin (Post Messages) with this exact account. "
            f"Visible -100 channel IDs sample: {sample_channels}"
        ) from exc


async def _upload_parallel(
    client: TelegramClient,
    file_path: Path,
    clean_name: str,
    progress_callback=None,
    workers: int = UPLOAD_WORKERS,
    part_size_kb: int = 512,
):
    """Uploads file parts concurrently across a small pool of MTProto senders."""
    file_size = file_path.stat().st_size
    part_size = part_size_kb * 1024
    part_count = math.ceil(file_size / part_size)
    is_big = file_size > 10 * 1024 * 1024
    file_id = utils.generate_random_long()

    dc_id = client.session.dc_id
    senders = []
    for _ in range(min(workers, max(1, part_count))):
        sender = await client._borrow_exported_sender(dc_id)
        senders.append(sender)

    queue: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue(maxsize=workers * 2)
    sent_bytes = 0
    progress_lock = asyncio.Lock()
    md5_hash = hashlib.md5() if not is_big else None

    async def _worker(sender):
        nonlocal sent_bytes
        while True:
            item = await queue.get()
            try:
                if item is None:
                    return
                part_index, chunk = item
                req = (
                    SaveBigFilePartRequest(
                        file_id=file_id,
                        file_part=part_index,
                        file_total_parts=part_count,
                        bytes=chunk,
                    )
                    if is_big
                    else SaveFilePartRequest(
                        file_id=file_id,
                        file_part=part_index,
                        bytes=chunk,
                    )
                )
                for retry in range(4):
                    try:
                        await sender(req)
                        break
                    except FloodWaitError as fw:
                        await asyncio.sleep(int(fw.seconds) + 2)
                    except Exception:
                        if retry == 3:
                            raise
                        await asyncio.sleep(1.5 * (retry + 1))

                if progress_callback:
                    async with progress_lock:
                        sent_bytes += len(chunk)
                        progress_callback(sent_bytes, file_size)
            finally:
                queue.task_done()

    worker_tasks = [asyncio.create_task(_worker(s)) for s in senders]

    try:
        with open(file_path, "rb") as f:
            for part_idx in range(part_count):
                chunk = f.read(part_size)
                if not chunk:
                    break
                if md5_hash is not None:
                    md5_hash.update(chunk)
                await queue.put((part_idx, chunk))

        for _ in senders:
            await queue.put(None)

        await asyncio.gather(*worker_tasks)
    finally:
        for t in worker_tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)
        for s in senders:
            try:
                await client._return_exported_sender(s)
            except Exception:
                pass

    if is_big:
        return InputFileBig(id=file_id, parts=part_count, name=clean_name)
    return InputFile(
        id=file_id,
        parts=part_count,
        name=clean_name,
        md5_checksum=md5_hash.hexdigest() if md5_hash else "",
    )


async def upload_video(
    client: TelegramClient,
    channel_id: int,
    file_path: Path,
    meta: dict,
    custom_title: str = "",
) -> int:
    """Uploads verified video as an uncompressed document with thumbnail and FloodWait recovery."""
    clean_name = sanitize_filename(file_path.name)
    thumb_path = await asyncio.to_thread(make_thumbnail, file_path, meta["duration"])
    caption = build_caption(clean_name, meta, custom_title)

    last_pct = {"val": -10}

    def progress(sent: int, total: int):
        if total <= 0:
            return
        pct = int((sent / total) * 100)
        if pct >= last_pct["val"] + 20 or pct == 100:
            last_pct["val"] = pct
            print(f"[upload] {clean_name}: {pct}% ({sent // (1024 * 1024)} / {total // (1024 * 1024)} MB)")

    try:
        entity = await resolve_target_entity(client, channel_id)
        uploaded = None
        fsize = file_path.stat().st_size

        for attempt in range(3):
            try:
                if uploaded is None:
                    if fsize >= 10 * 1024 * 1024:
                        try:
                            uploaded = await _upload_parallel(
                                client,
                                file_path,
                                clean_name,
                                progress_callback=progress,
                                workers=UPLOAD_WORKERS,
                                part_size_kb=512,
                            )
                        except Exception as exc:
                            print(f"[upload] Parallel upload fell back to standard uploader: {exc}")
                            uploaded = await client.upload_file(
                                str(file_path),
                                part_size_kb=512,
                                progress_callback=progress,
                            )
                    else:
                        uploaded = await client.upload_file(
                            str(file_path),
                            part_size_kb=512,
                            progress_callback=progress,
                        )
                msg = await client.send_file(
                    entity,
                    uploaded,
                    caption=caption,
                    parse_mode="html",
                    thumb=str(thumb_path) if thumb_path else None,
                    force_document=True,
                    attributes=[DocumentAttributeFilename(clean_name)],
                )
                return msg.id
            except FloodWaitError as fw:
                wait_s = int(fw.seconds) + 5
                print(f"[telegram] FloodWait {fw.seconds}s -> sleeping {wait_s}s (attempt {attempt + 1}/3)")
                await asyncio.sleep(wait_s)
        raise RuntimeError(f"Failed upload after retries: {clean_name}")
    finally:
        if thumb_path and thumb_path.exists():
            thumb_path.unlink(missing_ok=True)
