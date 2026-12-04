import asyncio
import html
import json
import re
import subprocess
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeFilename

import config

_DIALOG_ENTITIES: dict[int, object] = {}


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
    width = int(v_stream.get("width") or 0)
    height = int(v_stream.get("height") or 0)

    audios = []
    for s in streams:
        if s.get("codec_type") != "audio":
            continue
        lang = ((s.get("tags") or {}).get("language") or "und").upper()
        codec = (s.get("codec_name") or "AAC").upper()
        ch = int(s.get("channels") or 2)
        ch_lbl = "5.1" if ch >= 6 else "2.0"
        audios.append(f"* {codec} {ch_lbl} — {lang}")

    subs = []
    for s in streams:
        if s.get("codec_type") == "subtitle":
            lang = ((s.get("tags") or {}).get("language") or "ENG").upper()
            if lang not in subs:
                subs.append(lang)

    return {
        "duration": int(duration),
        "bitrate_kbps": bitrate,
        "video_codec": v_codec,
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


def build_caption(file_path: Path, meta: dict, custom_title: str = "") -> str:
    """Builds clean caption matching THE BACKROOM parser format."""
    dur = meta["duration"]
    hrs, rem = divmod(dur, 3600)
    mins = rem // 60
    dur_str = f"{hrs}hr {mins}min" if hrs else f"{mins}min"

    tv_ok = meta["video_codec"] in {"h264", "avc1", "hevc", "h265"}
    lines = []
    if custom_title:
        lines.append(f"<b>{html.escape(custom_title)}</b>\n")
    lines.append("<b>File Name:</b>")
    lines.append(f"<code>{html.escape(file_path.name)}</code>\n")
    lines.append(f"<b>Duration:</b> {dur_str}")
    if meta["bitrate_kbps"] > 0:
        lines.append(f"<b>Video Bitrate:</b> {meta['bitrate_kbps']} kbps")
    lines.append("")
    if tv_ok:
        lines.append("✅ Can be played on TV")
    if meta["subtitles"]:
        sub_lbl = "English" if any(s in ("ENG", "EN") for s in meta["subtitles"]) else meta["subtitles"][0]
        lines.append(f"✅ Has {html.escape(sub_lbl)} subtitles")
    lines.append("\n<b>Audio List:</b>")
    lines.extend(html.escape(a) for a in meta["audios"][:6])

    caption = "\n".join(lines)
    return caption[:1020]


async def create_client() -> TelegramClient:
    if not (config.TG_API_ID and config.TG_API_HASH and config.TG_SESSION):
        raise RuntimeError("Missing TG_API_ID, TG_API_HASH, or TG_SESSION secrets.")
    client = TelegramClient(StringSession(config.TG_SESSION), config.TG_API_ID, config.TG_API_HASH)
    await client.start()
    me = await client.get_me()

    _DIALOG_ENTITIES.clear()
    main_dialogs = await client.get_dialogs(limit=None, archived=False)
    arch_dialogs = await client.get_dialogs(limit=None, archived=True)
    all_dialogs = list(main_dialogs) + list(arch_dialogs)

    for d in all_dialogs:
        ent = getattr(d, "input_entity", None) or d.entity
        _DIALOG_ENTITIES[d.id] = ent

    unique_targets = set(config.CHANNELS.values())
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
    except ValueError:
        sample_channels = [cid for cid in _DIALOG_ENTITIES if str(cid).startswith("-100")][:15]
        raise RuntimeError(
            f"Channel {channel_id} is not accessible by this TG_SESSION account. "
            f"Join the channel as an Admin (Post Messages) with this exact account. "
            f"Visible -100 channel IDs sample: {sample_channels}"
        )


async def upload_video(
    client: TelegramClient,
    channel_id: int,
    file_path: Path,
    meta: dict,
    custom_title: str = "",
) -> int:
    """Uploads verified video as an uncompressed document with thumbnail and FloodWait recovery."""
    thumb_path = make_thumbnail(file_path, meta["duration"])
    caption = build_caption(file_path, meta, custom_title)
    clean_name = re.sub(r"\s+", ".", file_path.name.strip())

    last_pct = {"val": -10}

    def progress(sent: int, total: int):
        if total <= 0:
            return
        pct = int((sent / total) * 100)
        if pct >= last_pct["val"] + 20:
            last_pct["val"] = pct
            print(f"[upload] {file_path.name}: {pct}% ({sent // (1024 * 1024)} / {total // (1024 * 1024)} MB)")

    try:
        entity = await resolve_target_entity(client, channel_id)
        for attempt in range(3):
            try:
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
        raise RuntimeError(f"Failed upload after retries: {file_path.name}")
    finally:
        if thumb_path and thumb_path.exists():
            thumb_path.unlink(missing_ok=True)
