import os
import re
import io
import time
import asyncio
import logging
import aiohttp
from PIL import Image, ImageDraw
from telethon import TelegramClient, events, Button
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo
from telethon.errors import FloodWaitError

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("backroom_renamer")

# ============================================================================
# 1. CONFIGURATION & 33-CHANNEL MAP
# ============================================================================

API_ID = int((os.environ.get("API_ID") or os.environ.get("TG_API_ID") or "0").strip() or 0)
API_HASH = (os.environ.get("API_HASH") or os.environ.get("TG_API_HASH") or "").strip()
RENAMER_BOT_TOKEN = (os.environ.get("RENAMER_BOT_TOKEN") or "").strip()
USER_SESSION = (os.environ.get("TELETHON_STRING_SESSION") or os.environ.get("TG_SESSION") or "").strip()

ADMIN_IDS = {
    int(x.strip())
    for x in re.split(r"[\s,;]+", os.environ.get("ADMIN_TELEGRAM_IDS", "1405012211"))
    if x.strip().lstrip("-").isdigit()
}

WEB_API_URL = os.environ.get("WEB_API_URL", "https://thebackroom.lol").rstrip("/")
ADMIN_SYNC_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()

BRAND_TAG = os.environ.get("BRAND_TAG", "THE_BACKROOM").strip()
AUTO_MODE = os.environ.get("AUTO_RENAME_ON_START", "1").strip() == "1"
DELETE_OLD_POST = os.environ.get("DELETE_OLD_POST", "1").strip() == "1"

CHANNEL_MAP = {
    "ACTION": -1004426568341,
    "ADVENTURE": -1004340587084,
    "AMHARIC": -1004308570128,
    "AMHARIC_DUBBED": -1005700463338,
    "ANIMATION": -1003778945725,
    "ANIME": -1004390808391,
    "CHINESE_DONGHUA": -1004360857406,
    "CLASSIC_90S": -1004417772045,
    "COMEDY": -1003974836049,
    "CRIME": -1004614272706,
    "DOCUMENTARY": -1004437219452,
    "ENGLISH": -1003900997247,
    "EUROPEAN": -1004403130369,
    "FAMILY": -1004350676436,
    "FANTASY": -1004397513777,
    "FRANCHISE_VAULT": -1004451670208,
    "HINDI": -1004364094932,
    "HORROR": -1004416107106,
    "KOREAN": -1003974632071,
    "MYSTERY": -1003671025575,
    "OTHER": -1003900997247,
    "ROMANCE": -1004374667216,
    "SCIFI": -1004472788442,
    "SERIES": -1005680288077,
    "SERIES_2": -1005980392497,
    "SERIES_3": -1006068218538,
    "SERIES_4": -1003602783407,
    "SERIES_INDEX": -1005609966570,
    "SOUTH_INDIAN": -1004306125737,
    "THRILLER": -1004493281064,
    "TURKISH": -1003605533639,
    "UPCOMING": -1004356513920,
    "WAR_HISTORY": -1004348301678,
}

EXCLUDED_AUTO_CHANNELS = {
    CHANNEL_MAP["SERIES_INDEX"],
    CHANNEL_MAP["UPCOMING"],
}

CHANNEL_ID_TO_NAME = {}
for _cname, _cid in CHANNEL_MAP.items():
    CHANNEL_ID_TO_NAME.setdefault(_cid, _cname)

_env_storage_ids = {
    int(x.strip())
    for x in re.split(r"[\s,;]+", os.environ.get("STORAGE_CHANNEL_IDS", ""))
    if x.strip().lstrip("-").isdigit()
}
STORAGE_CHANNEL_IDS = _env_storage_ids or {
    cid for cid in CHANNEL_MAP.values() if cid not in EXCLUDED_AUTO_CHANNELS
}

WORK_DIR = "/tmp/br_renamer"
os.makedirs(WORK_DIR, exist_ok=True)
THUMB_PATH = os.path.join(WORK_DIR, "brand_thumb.jpg")

PENDING_MANUAL = {}
AWAITING_CUSTOM = {}
ACTIVE_JOBS = set()
BATCH_CANCEL = False


# ============================================================================
# 2. BRANDED 320x320 JPEG THUMBNAIL ENGINE (TELEGRAM SPEC: <=320px, <=200KB)
# ============================================================================

def save_custom_thumb_bytes(img_bytes: bytes, out_path: str = THUMB_PATH) -> str:
    img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    img.thumbnail((320, 320), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (320, 320), (0, 0, 0))
    ox = (320 - img.width) // 2
    oy = (320 - img.height) // 2
    canvas.paste(img, (ox, oy))
    canvas.save(out_path, format="JPEG", quality=88, optimize=True)
    return out_path


def build_default_thumbnail(out_path: str = THUMB_PATH) -> str:
    for candidate in ("logo.png", "logo.jpg", "brand_logo.png", "assets/logo.png"):
        if os.path.isfile(candidate):
            try:
                with open(candidate, "rb") as f:
                    log.info("Loaded repo logo for thumbnail: %s", candidate)
                    return save_custom_thumb_bytes(f.read(), out_path)
            except Exception as e:
                log.warning("Could not load %s: %s", candidate, e)

    size = 320
    canvas = Image.new("RGB", (size, size), (0, 0, 0))
    badge_size = 240
    badge = Image.new("RGBA", (badge_size, badge_size), (0, 0, 0, 255))

    pad = int(badge_size * 0.14)
    w_box = badge_size - (pad * 2)
    h_box = badge_size - (pad * 2)
    x0, y0 = pad, pad
    mid_y = pad + h_box // 2
    stem_w = int(w_box * 0.56)

    mask = Image.new("L", (badge_size, badge_size), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rectangle([x0, y0, x0 + stem_w, y0 + h_box], fill=255)
    top_r = h_box // 4
    bot_r = h_box // 4 + 2
    mdraw.ellipse([x0 + stem_w - top_r, y0, x0 + stem_w + top_r, mid_y + 2], fill=255)
    mdraw.ellipse([x0 + stem_w - bot_r, mid_y - 2, x0 + stem_w + bot_r + 3, y0 + h_box], fill=255)

    stripes = Image.new("RGBA", (badge_size, badge_size), (0, 0, 0, 255))
    sdraw = ImageDraw.Draw(stripes)
    step = max(4, badge_size // 22)
    bar_w = max(2, step // 2)
    for sx in range(x0, x0 + w_box + step, step):
        sdraw.rectangle([sx, y0, sx + bar_w, y0 + h_box], fill=(255, 255, 255, 255))

    cx = x0 + int(w_box * 0.44)
    hall_w = int(w_box * 0.24)
    hall_h = int(h_box * 0.34)
    sdraw.rectangle([cx - hall_w // 2, mid_y - hall_h // 2, cx + hall_w // 2, mid_y + hall_h // 2], fill=(8, 10, 16, 255))
    door_w = max(4, hall_w // 3)
    door_h = max(8, hall_h // 2)
    sdraw.rectangle([cx - door_w // 2, mid_y - door_h // 2, cx + door_w // 2, mid_y + door_h // 2], fill=(245, 197, 24, 255))

    badge.paste(stripes, (0, 0), mask)
    ox = (size - badge_size) // 2
    oy = (size - badge_size) // 2
    canvas.paste(badge.convert("RGB"), (ox, oy))
    canvas.save(out_path, format="JPEG", quality=88, optimize=True)
    return out_path


build_default_thumbnail(THUMB_PATH)


# ============================================================================
# 3. CLEAN FILENAME NORMALIZER (MATCHES Web.js RULES)
# ============================================================================

STRIP_PREFIX_RX = re.compile(
    r"^(?:\[\s*(?:CF|MFA|CC|SO|AE|MM|PSA|YTS|RARBG|PAHE|T4TSA|AMZN|NF|DFBC|TOONWORLD4ALL|TAMILMV|1TAMILMV|M4U)\s*\]|"
    r"\(\s*(?:CF|MFA|CC|SO|AE|MM|PSA|YTS|RARBG|PAHE|T4TSA|AMZN|NF|DFBC)\s*\)|"
    r"(?:CF|MFA|CC|SO|AE|MM|PSA|YTS|RARBG|PAHE|T4TSA|DFBC|TOONWORLD4ALL|TOONWORLD|KATMOVIEHD|VEGAMOVIES|MOVIESMOD|FILMYZILLA|HDHUB4U|TAMILMV|1TAMILMV|TAMILBLASTERS|SKYMOVIESHD|M4U)(?:\b|(?=_))[\s._\-:|]+)+",
    re.I,
)


def is_dirty_filename(fn: str) -> bool:
    if not fn:
        return True
    low = fn.lower()
    if BRAND_TAG.lower() not in low:
        return True
    if re.search(r"[@#][a-z0-9_]{2,}|pahe\.in|t4tsa|tamilmv|vegamovies|moviesmod|katmovie|hdhub4u|1tamilmv|yts\.|rarbg", low):
        return True
    return False


def build_clean_filename(orig_name: str, caption: str = "", custom_title: str = "") -> str:
    ext_m = re.search(r"\.(mkv|mp4|avi|webm|m4v)$", orig_name or "", re.I)
    ext = ("." + ext_m.group(1).lower()) if ext_m else ".mkv"

    blob = f"{orig_name or ''} {caption or ''}"
    qual_m = re.search(r"\b(2160p|4K|1080p|720p|480p|360p)\b", blob, re.I)
    qual = "4K" if (qual_m and qual_m.group(1).upper() in ("2160P", "4K")) else (qual_m.group(1).lower() if qual_m else "720p")

    codec = "x265" if re.search(r"\b(x265|HEVC|10bit)\b", blob, re.I) else ("x264" if re.search(r"\bx264\b", blob, re.I) else "")
    se_m = re.search(r"\bS(?:eason)?\s*0*(\d{1,2})\s*[\s._\-]*(?:E|Ep|Episode)\s*0*(\d{1,3})\b", blob, re.I)
    se_tag = f"S{int(se_m.group(1)):02d}E{int(se_m.group(2)):02d}" if se_m else ""

    if custom_title:
        base_title = custom_title.strip()
    else:
        raw = re.sub(r"\.(mkv|mp4|avi|webm|m4v|ts)$", "", orig_name or "", flags=re.I)
        raw = re.sub(r"(?:^|[._\-\s])(?:TG[_\-.]*)?[@#][a-zA-Z0-9_]+(?:[._\-][a-zA-Z0-9_]+){0,3}", " ", raw)
        for _ in range(4):
            nxt = STRIP_PREFIX_RX.sub("", raw).strip()
            if nxt == raw:
                break
            raw = nxt
        raw = re.sub(r"\[[^\]]+\]", " ", raw)
        raw = re.sub(
            r"\b(?:S\d{1,2}E\d{1,3}|\d{1,2}x\d{1,3}|480p|720p|1080p|2160p|4K|10bit|8bit|"
            r"WEB[\-\s]?DL|WEBRip|BluRay|BRRip|HDRip|HDCAM|x264|x265|HEVC|AAC\s*2\.0|AAC|"
            r"AC3|DDP5\.1|ESub|ESubs|Pahe\.in|Pahe|T4TSA|PSA|YTS|RARBG|Dual\s*Audio|Multi\s*Audio)\b.*$",
            "",
            raw,
            flags=re.I,
        )
        base_title = re.sub(r"[._\-]+", " ", raw).strip()
        if len(base_title) < 2 and caption:
            first_line = caption.splitlines()[0].strip()
            base_title = re.sub(r"[._\-]+", " ", STRIP_PREFIX_RX.sub("", first_line)).strip()

    if not base_title or len(base_title) < 2:
        base_title = "Movie"

    slug_title = re.sub(r"[^\w\s\-()']", "", base_title)
    slug_title = re.sub(r"\s+", ".", slug_title.strip()).strip(".")

    parts = [slug_title]
    if se_tag:
        parts.append(se_tag)
    parts.append(qual)
    if codec:
        parts.append(codec)
    parts.append(BRAND_TAG)

    clean = ".".join(p for p in parts if p) + ext
    return re.sub(r"\.{2,}", ".", clean)


# ============================================================================
# 4. CORE DOWNLOAD -> THUMBNAIL -> RE-UPLOAD PIPELINE
# ============================================================================

def extract_media_info(msg):
    doc = getattr(msg, "document", None)
    if not doc:
        return None
    mime = (getattr(doc, "mime_type", "") or "").lower()
    fn = ""
    w, h, dur = 0, 0, 0
    for attr in getattr(doc, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeFilename):
            fn = attr.file_name or ""
        elif isinstance(attr, DocumentAttributeVideo):
            w = attr.w or 0
            h = attr.h or 0
            dur = attr.duration or 0
    if not (mime.startswith("video/") or re.search(r"\.(mkv|mp4|avi|mov|webm|m4v)$", fn, re.I)):
        return None
    return {
        "doc": doc,
        "file_name": fn,
        "mime_type": mime or "video/x-matroska",
        "w": w,
        "h": h,
        "dur": dur,
        "size": getattr(doc, "size", 0),
    }


async def notify_web_file_replaced(old_channel_id: int, old_msg_id: int, new_channel_id: int, new_msg):
    if not WEB_API_URL or not ADMIN_SYNC_SECRET:
        return
    info = extract_media_info(new_msg)
    if not info:
        return
    payload = {
        "old_storage_channel_id": old_channel_id,
        "old_storage_message_id": old_msg_id,
        "new_storage_channel_id": new_channel_id,
        "new_storage_message_id": new_msg.id,
        "new_file_id": "",
        "new_file_name": info["file_name"],
        "new_file_size": info["size"],
    }
    try:
        async with aiohttp.ClientSession() as sess:
            await sess.post(
                f"{WEB_API_URL}/api/v1/admin/replace-file",
                json=payload,
                headers={"X-Telegram-Bot-Api-Secret-Token": ADMIN_SYNC_SECRET},
                timeout=aiohttp.ClientTimeout(total=10),
            )
    except Exception as e:
        log.warning("Web replace-file notify failed: %s", e)


async def process_and_reupload(
    client: TelegramClient,
    src_msg,
    target_chat_id: int,
    new_filename: str,
    status_msg=None,
    delete_old: bool = False,
):
    job_key = f"{src_msg.chat_id}:{src_msg.id}"
    if job_key in ACTIVE_JOBS:
        return None
    ACTIVE_JOBS.add(job_key)

    safe_disk_name = re.sub(r"[^A-Za-z0-9._\-()]", "_", new_filename)
    local_path = os.path.join(WORK_DIR, f"{int(time.time())}_{safe_disk_name}")
    last_edit = [0.0]

    def make_progress_cb(stage_lbl: str):
        async def _cb(current: int, total: int):
            if not status_msg:
                return
            now = time.time()
            if now - last_edit[0] < 4.0 and current < total:
                return
            last_edit[0] = now
            pct = int((current / max(1, total)) * 100)
            mb_c = current / (1024 * 1024)
            mb_t = total / (1024 * 1024)
            try:
                await status_msg.edit(
                    f"⚙️ <b>{stage_lbl}</b>\n"
                    f"📄 <code>{new_filename}</code>\n"
                    f"📊 {pct}% ({mb_c:.1f} / {mb_t:.1f} MB)",
                    parse_mode="html",
                )
            except Exception:
                pass
        return _cb

    try:
        info = extract_media_info(src_msg)
        if not info:
            return None

        while True:
            try:
                await client.download_media(
                    src_msg,
                    file=local_path,
                    progress_callback=make_progress_cb("Downloading from storage..."),
                )
                break
            except FloodWaitError as fw:
                await asyncio.sleep(fw.seconds + 2)

        attrs = [DocumentAttributeFilename(file_name=new_filename)]
        if info["w"] and info["h"]:
            attrs.append(
                DocumentAttributeVideo(
                    duration=int(info["dur"] or 0),
                    w=int(info["w"]),
                    h=int(info["h"]),
                    supports_streaming=True,
                )
            )

        clean_caption = re.sub(r"@[a-zA-Z0-9_]+", "", src_msg.raw_text or "").strip()
        if BRAND_TAG not in clean_caption:
            clean_caption = (clean_caption + f"\n\n🎬 {BRAND_TAG}").strip()

        sent = None
        while True:
            try:
                sent = await client.send_file(
                    target_chat_id,
                    file=local_path,
                    caption=clean_caption,
                    thumb=THUMB_PATH,
                    attributes=attrs,
                    force_document=True,
                    supports_streaming=True,
                    progress_callback=make_progress_cb("Re-uploading with brand thumbnail..."),
                )
                break
            except FloodWaitError as fw:
                await asyncio.sleep(fw.seconds + 2)

        if sent and delete_old and src_msg.chat_id:
            await notify_web_file_replaced(src_msg.chat_id, src_msg.id, target_chat_id, sent)
            try:
                await client.delete_messages(src_msg.chat_id, [src_msg.id])
            except Exception as e_del:
                log.warning("Could not delete old message %s: %s", src_msg.id, e_del)

        return sent
    finally:
        ACTIVE_JOBS.discard(job_key)
        if os.path.exists(local_path):
            try:
                os.remove(local_path)
            except Exception:
                pass


# ============================================================================
# 5. BOT COMMANDS & AUTO/MANUAL EVENT HANDLERS
# ============================================================================

async def main():
    if not API_ID or not API_HASH or not RENAMER_BOT_TOKEN:
        raise RuntimeError("Missing API_ID, API_HASH, or RENAMER_BOT_TOKEN")

    bot = await TelegramClient("br_renamer_bot", API_ID, API_HASH).start(bot_token=RENAMER_BOT_TOKEN)
    reader = None
    if USER_SESSION:
        reader = await TelegramClient(StringSession(USER_SESSION), API_ID, API_HASH).start()

    @bot.on(events.NewMessage(pattern=r"^/start(?:\s|$)"))
    async def cmd_start(ev):
        if ev.sender_id not in ADMIN_IDS:
            return
        mode_txt = "🟢 ON (Auto-renaming channel uploads)" if AUTO_MODE else "⚪ OFF (Manual mode only)"
        await ev.reply(
            f"🎬 <b>THE BACKROOM — File Renamer & Thumbnail Bot</b>\n\n"
            f"<b>Auto Mode:</b> {mode_txt}\n"
            f"<b>Brand Tag:</b> <code>.{BRAND_TAG}</code>\n"
            f"<b>Delete Old Post:</b> <code>{'YES' if DELETE_OLD_POST else 'NO'}</code>\n"
            f"<b>Active Storage Channels:</b> <code>{len(STORAGE_CHANNEL_IDS)}</code>\n\n"
            f"<b>Manual Commands:</b>\n"
            f"• Forward any video/file here to rename & re-upload\n"
            f"• Send a logo photo with caption <code>/setthumb</code> to update thumbnail\n"
            f"• <code>/channels</code> — View all 33 mapped channels\n"
            f"• <code>/auto on</code> or <code>/auto off</code> — Toggle auto channel renamer\n"
            f"• <code>/batch ANIME 10 50</code> (or channel ID) — Batch rename range\n"
            f"• <code>/stopbatch</code> — Stop active batch scan",
            parse_mode="html",
        )

    @bot.on(events.NewMessage(pattern=r"^/channels$"))
    async def cmd_channels(ev):
        if ev.sender_id not in ADMIN_IDS:
            return
        lines = ["📋 <b>Configured Storage Channels:</b>\n"]
        for name, cid in CHANNEL_MAP.items():
            state = "🟢 AUTO" if cid in STORAGE_CHANNEL_IDS else "⏸ SKIP"
            lines.append(f"• <b>{name}</b>: <code>{cid}</code> [{state}]")
        await ev.reply("\n".join(lines), parse_mode="html")

    @bot.on(events.NewMessage(pattern=r"^/setthumb(?:\s|$)"))
    async def cmd_setthumb(ev):
        if ev.sender_id not in ADMIN_IDS:
            return
        src = ev.message if ev.photo else (await ev.get_reply_message() if ev.is_reply else None)
        if not src or not src.photo:
            return await ev.reply("⚠️ Send your logo photo with caption <code>/setthumb</code> (or reply to a photo with <code>/setthumb</code>).", parse_mode="html")
        raw = await bot.download_media(src, file=bytes)
        save_custom_thumb_bytes(raw, THUMB_PATH)
        await bot.send_file(ev.chat_id, THUMB_PATH, caption="✅ Brand thumbnail updated (320×320 JPEG).")

    @bot.on(events.NewMessage(pattern=r"^/auto\s+(on|off)$"))
    async def cmd_auto(ev):
        global AUTO_MODE
        if ev.sender_id not in ADMIN_IDS:
            return
        AUTO_MODE = ev.pattern_match.group(1).lower() == "on"
        await ev.reply(f"✅ Auto-Rename Mode is now <b>{'ON' if AUTO_MODE else 'OFF'}</b>.", parse_mode="html")

    @bot.on(events.NewMessage(pattern=r"^/stopbatch$"))
    async def cmd_stopbatch(ev):
        global BATCH_CANCEL
        if ev.sender_id not in ADMIN_IDS:
            return
        BATCH_CANCEL = True
        await ev.reply("🛑 Stopping batch renamer after current file...")

    @bot.on(events.NewMessage(pattern=r"^/batch\s+([A-Za-z0-9_-]+)\s+(\d+)\s+(\d+)$"))
    async def cmd_batch(ev):
        global BATCH_CANCEL
        if ev.sender_id not in ADMIN_IDS:
            return
        src_client = reader or bot
        raw_target = ev.pattern_match.group(1).strip()
        if raw_target.lstrip("-").isdigit():
            cid = int(raw_target)
        else:
            cid = CHANNEL_MAP.get(raw_target.upper())
            if not cid:
                return await ev.reply(
                    f"⚠️ Unknown channel name <code>{raw_target}</code>. Send /channels to see valid names.",
                    parse_mode="html",
                )
        s_id = int(ev.pattern_match.group(2))
        e_id = int(ev.pattern_match.group(3))
        if e_id < s_id or (e_id - s_id) > 250:
            return await ev.reply("⚠️ Range must be 1 to 250 messages.")

        BATCH_CANCEL = False
        cname = CHANNEL_ID_TO_NAME.get(cid, str(cid))
        st = await ev.reply(f"🔍 Scanning <b>{cname}</b> (<code>{cid}</code>) messages <code>{s_id}..{e_id}</code>...", parse_mode="html")
        done, skipped = 0, 0
        for mid in range(s_id, e_id + 1):
            if BATCH_CANCEL:
                break
            try:
                m = await src_client.get_messages(cid, ids=mid)
                info = extract_media_info(m) if m else None
                if not info or not is_dirty_filename(info["file_name"]):
                    skipped += 1
                    continue
                new_fn = build_clean_filename(info["file_name"], m.raw_text or "")
                res = await process_and_reupload(src_client, m, cid, new_fn, status_msg=st, delete_old=DELETE_OLD_POST)
                if res:
                    done += 1
                await asyncio.sleep(1.5)
            except FloodWaitError as fw:
                await asyncio.sleep(fw.seconds + 2)
            except Exception as err:
                log.warning("Batch err %s: %s", mid, err)
                skipped += 1

        await st.edit(
            f"✅ <b>Batch Finished ({cname})</b>\n"
            f"Renamed & re-uploaded: <b>{done}</b>\n"
            f"Skipped: <b>{skipped}</b>",
            parse_mode="html",
        )

    # MANUAL MODE: Admin forwards a file or sends custom filename
    @bot.on(events.NewMessage(func=lambda e: e.is_private and e.sender_id in ADMIN_IDS))
    async def on_admin_dm(ev):
        uid = ev.sender_id
        if uid in AWAITING_CUSTOM and ev.raw_text and not ev.raw_text.startswith("/"):
            pkey = AWAITING_CUSTOM.pop(uid)
            item = PENDING_MANUAL.get(pkey)
            if not item:
                return await ev.reply("⚠️ Session expired. Forward the file again.")
            custom_fn = build_clean_filename(item["orig_name"], "", custom_title=ev.raw_text.strip())
            item["new_name"] = custom_fn
            return await ev.reply(
                f"✏️ <b>Updated Filename:</b>\n<code>{custom_fn}</code>",
                parse_mode="html",
                buttons=[
                    [Button.inline("✅ Re-upload Now", data=f"ren_go:{pkey}".encode())],
                    [Button.inline("❌ Cancel", data=f"ren_no:{pkey}".encode())],
                ],
            )

        info = extract_media_info(ev.message)
        if not info:
            return
        fwd = getattr(ev.message, "fwd_from", None)
        orig_cid = getattr(getattr(fwd, "from_id", None), "channel_id", None)
        target_cid = int(f"-100{orig_cid}") if orig_cid else ev.chat_id
        orig_mid = getattr(fwd, "channel_post", None) or ev.message.id

        new_fn = build_clean_filename(info["file_name"], ev.message.raw_text or "")
        pkey = f"{uid}_{ev.message.id}"
        PENDING_MANUAL[pkey] = {
            "src_msg": ev.message,
            "orig_cid": int(f"-100{orig_cid}") if orig_cid else 0,
            "orig_mid": orig_mid,
            "target_cid": target_cid,
            "orig_name": info["file_name"],
            "new_name": new_fn,
        }
        target_label = f"{CHANNEL_ID_TO_NAME[target_cid]} ({target_cid})" if target_cid in CHANNEL_ID_TO_NAME else str(target_cid)
        await ev.reply(
            f"🎬 <b>Ready to Rename & Re-upload</b>\n"
            f"<b>Old:</b> <code>{info['file_name']}</code>\n"
            f"<b>New:</b> <code>{new_fn}</code>\n"
            f"<b>Target:</b> <code>{target_label}</code>\n"
            f"<b>Thumbnail:</b> THE BACKROOM (320×320)",
            parse_mode="html",
            buttons=[
                [Button.inline("✅ Rename & Re-upload", data=f"ren_go:{pkey}".encode())],
                [
                    Button.inline("✏️ Custom Name", data=f"ren_ed:{pkey}".encode()),
                    Button.inline("❌ Cancel", data=f"ren_no:{pkey}".encode()),
                ],
            ],
        )

    @bot.on(events.CallbackQuery(pattern=rb"^ren_(go|ed|no):(.+)$"))
    async def on_manual_cb(ev):
        if ev.sender_id not in ADMIN_IDS:
            return await ev.answer("Unauthorized", alert=True)
        act = ev.data_match.group(1).decode()
        pkey = ev.data_match.group(2).decode()
        item = PENDING_MANUAL.get(pkey)
        if not item:
            return await ev.answer("Expired", alert=True)

        if act == "no":
            PENDING_MANUAL.pop(pkey, None)
            return await ev.edit("❌ Cancelled.")
        if act == "ed":
            AWAITING_CUSTOM[ev.sender_id] = pkey
            return await ev.edit(
                "✏️ Send the clean movie/series title now (e.g. <code>The Odyssey 2026</code>):",
                parse_mode="html",
            )

        await ev.answer("Starting...")
        st = await ev.edit(f"⏳ Preparing <code>{item['new_name']}</code>...", parse_mode="html")
        sent = await process_and_reupload(
            bot,
            item["src_msg"],
            item["target_cid"],
            item["new_name"],
            status_msg=st,
            delete_old=False,
        )
        if sent and DELETE_OLD_POST and item["orig_cid"] and item["orig_mid"]:
            await notify_web_file_replaced(item["orig_cid"], item["orig_mid"], item["target_cid"], sent)
            try:
                await bot.delete_messages(item["orig_cid"], [item["orig_mid"]])
            except Exception:
                pass
        PENDING_MANUAL.pop(pkey, None)
        await st.edit(f"✅ <b>Done!</b> Re-uploaded as:\n<code>{item['new_name']}</code>", parse_mode="html")

    # AUTO MODE: Watches all 30 active storage channels for dirty filenames
    @bot.on(events.NewMessage(func=lambda e: e.is_channel))
    async def on_channel_post(ev):
        if not AUTO_MODE:
            return
        if STORAGE_CHANNEL_IDS and ev.chat_id not in STORAGE_CHANNEL_IDS:
            return
        info = extract_media_info(ev.message)
        if not info or not is_dirty_filename(info["file_name"]):
            return
        new_fn = build_clean_filename(info["file_name"], ev.message.raw_text or "")
        cname = CHANNEL_ID_TO_NAME.get(ev.chat_id, str(ev.chat_id))
        log.info("Auto-renaming [%s] %s -> %s", cname, info["file_name"], new_fn)
        await process_and_reupload(bot, ev.message, ev.chat_id, new_fn, delete_old=DELETE_OLD_POST)

    log.info("THE BACKROOM Renamer Bot running (AUTO_MODE=%s, channels=%d)...", AUTO_MODE, len(STORAGE_CHANNEL_IDS))
    await bot.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
