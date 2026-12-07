import os
import re
import io
import time
import json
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

API_ID = int(os.environ.get("API_ID", "0") or 0)
API_HASH = os.environ.get("API_HASH", "").strip()
RENAMER_BOT_TOKEN = os.environ.get("RENAMER_BOT_TOKEN", "").strip()
USER_SESSION = os.environ.get("TELETHON_STRING_SESSION", "").strip()

ADMIN_IDS = {
    int(x.strip())
    for x in re.split(r"[\s,;]+", os.environ.get("ADMIN_TELEGRAM_IDS", "1405012211"))
    if x.strip().lstrip("-").isdigit()
}
STORAGE_CHANNEL_IDS = {
    int(x.strip())
    for x in re.split(r"[\s,;]+", os.environ.get("STORAGE_CHANNEL_IDS", ""))
    if x.strip().lstrip("-").isdigit()
}
VERIFY_CHANNEL_ID = int(os.environ.get("VERIFY_CHANNEL_ID", "0") or 0)
WEB_API_URL = os.environ.get("WEB_API_URL", "https://thebackroom.lol").rstrip("/")
ADMIN_SYNC_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()

BRAND_TAG = os.environ.get("BRAND_TAG", "THE_BACKROOM").strip()
AUTO_MODE = os.environ.get("AUTO_RENAME_ON_START", "1").strip() == "1"
DELETE_OLD_POST = os.environ.get("DELETE_OLD_POST", "1").strip() == "1"
WORK_DIR = "/tmp/br_renamer"
os.makedirs(WORK_DIR, exist_ok=True)

PENDING_MANUAL = {}   # key -> dict(chat_id, msg_id, target_channel, new_name, orig_name)
AWAITING_CUSTOM = {}  # user_id -> pending_key
ACTIVE_JOBS = set()
BATCH_CANCEL = False


# ============================================================================
# 1. BRANDED 320x320 JPEG THUMBNAIL GENERATOR (TELEGRAM SPEC: <=320px, <=200KB)
# ============================================================================

def build_brand_thumbnail(out_path: str, poster_bytes: bytes | None = None) -> str:
    size = 320
    canvas = Image.new("RGB", (size, size), (0, 0, 0))

    if poster_bytes:
        try:
            bg = Image.open(io.BytesIO(poster_bytes)).convert("RGB")
            bg_ratio = bg.width / max(1, bg.height)
            if bg_ratio > 1:
                nh = size
                nw = int(size * bg_ratio)
            else:
                nw = size
                nh = int(size / max(0.1, bg_ratio))
            bg = bg.resize((nw, nh), Image.Resampling.LANCZOS)
            left = (nw - size) // 2
            top = (nh - size) // 2
            canvas.paste(bg.crop((left, top, left + size, top + size)), (0, 0))
        except Exception:
            pass

    # Draw striped-B THE BACKROOM emblem (full center if no poster, or bottom-right badge if poster exists)
    badge_size = 96 if poster_bytes else 240
    badge = Image.new("RGBA", (badge_size, badge_size), (0, 0, 0, 235 if poster_bytes else 255))
    draw = ImageDraw.Draw(badge)

    pad = int(badge_size * 0.14)
    w_box = badge_size - (pad * 2)
    h_box = badge_size - (pad * 2)

    # Vertical white bars inside B silhouette
    mask = Image.new("L", (badge_size, badge_size), 0)
    mdraw = ImageDraw.Draw(mask)
    x0, y0 = pad, pad
    mid_y = pad + h_box // 2
    stem_w = int(w_box * 0.56)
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

    # Inner dark hallway + glowing doorway
    cx = x0 + int(w_box * 0.44)
    cy = mid_y
    hall_w = int(w_box * 0.24)
    hall_h = int(h_box * 0.34)
    sdraw.rectangle([cx - hall_w // 2, cy - hall_h // 2, cx + hall_w // 2, cy + hall_h // 2], fill=(8, 10, 16, 255))
    door_w = max(4, hall_w // 3)
    door_h = max(8, hall_h // 2)
    sdraw.rectangle([cx - door_w // 2, cy - door_h // 2, cx + door_w // 2, cy + door_h // 2], fill=(245, 197, 24, 255))

    badge.paste(stripes, (0, 0), mask)
    if poster_bytes:
        draw.rounded_rectangle([1, 1, badge_size - 2, badge_size - 2], radius=18, outline=(245, 197, 24, 210), width=2)
        canvas.paste(badge.convert("RGB"), (size - badge_size - 12, size - badge_size - 12))
    else:
        ox = (size - badge_size) // 2
        oy = (size - badge_size) // 2
        canvas.paste(badge.convert("RGB"), (ox, oy))

    canvas.save(out_path, format="JPEG", quality=88, optimize=True)
    return out_path


DEFAULT_THUMB_PATH = build_brand_thumbnail(os.path.join(WORK_DIR, "default_brand_thumb.jpg"))


# ============================================================================
# 2. CLEAN FILENAME NORMALIZER (MATCHES Web.js RULES)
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
        raw = re.sub(r"\b(?:S\d{1,2}E\d{1,3}|\d{1,2}x\d{1,3}|480p|720p|1080p|2160p|4K|10bit|8bit|WEB[\-\s]?DL|WEBRip|BluRay|BRRip|HDRip|HDCAM|x264|x265|HEVC|AAC\s*2\.0|AAC|AC3|DDP5\.1|ESub|ESubs|Pahe\.in|Pahe|T4TSA|PSA|YTS|RARBG|Dual\s*Audio|Multi\s*Audio)\b.*$", "", raw, flags=re.I)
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
# 3. CORE DOWNLOAD -> THUMBNAIL -> RE-UPLOAD PIPELINE
# ============================================================================

def extract_media_info(msg):
    doc = msg.document or (msg.video if getattr(msg, "video", None) else None)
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
    return {"doc": doc, "file_name": fn, "mime_type": mime or "video/x-matroska", "w": w, "h": h, "dur": dur, "size": getattr(doc, "size", 0)}


async def notify_web_file_replaced(old_channel_id: int, old_msg_id: int, new_channel_id: int, new_msg):
    if not WEB_API_URL or not ADMIN_SYNC_SECRET:
        return
    info = extract_media_info(new_msg)
    if not info:
        return
    try:
        from telethon.utils import pack_bot_file_id
        bot_fid = pack_bot_file_id(info["doc"])
    except Exception:
        bot_fid = ""
    payload = {
        "old_storage_channel_id": old_channel_id,
        "old_storage_message_id": old_msg_id,
        "new_storage_channel_id": new_channel_id,
        "new_storage_message_id": new_msg.id,
        "new_file_id": bot_fid,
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


async def process_and_reupload(client: TelegramClient, src_msg, target_chat_id: int, new_filename: str, status_msg=None, delete_old: bool = False):
    job_key = f"{src_msg.chat_id}:{src_msg.id}"
    if job_key in ACTIVE_JOBS:
        return None
    ACTIVE_JOBS.add(job_key)
    local_path = os.path.join(WORK_DIR, f"{int(time.time())}_{new_filename}")
    last_edit = [0.0]

    async def progress_cb(stage_lbl: str, current: int, total: int):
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

    try:
        info = extract_media_info(src_msg)
        if not info:
            return None

        await client.download_media(
            src_msg,
            file=local_path,
            progress_callback=lambda c, t: asyncio.create_task(progress_cb("Downloading from storage...", c, t)),
        )

        attrs = [DocumentAttributeFilename(file_name=new_filename)]
        if info["w"] and info["h"]:
            attrs.append(DocumentAttributeVideo(duration=int(info["dur"] or 0), w=int(info["w"]), h=int(info["h"]), supports_streaming=True))

        clean_caption = re.sub(r"@[a-zA-Z0-9_]+", "", src_msg.raw_text or "").strip()
        if BRAND_TAG not in clean_caption:
            clean_caption = (clean_caption + f"\n\n🎬 @{BRAND_TAG}").strip()

        sent = await client.send_file(
            target_chat_id,
            file=local_path,
            caption=clean_caption,
            thumb=DEFAULT_THUMB_PATH,
            attributes=attrs,
            force_document=True,
            supports_streaming=True,
            progress_callback=lambda c, t: asyncio.create_task(progress_cb("Re-uploading with brand thumb...", c, t)),
        )

        if delete_old and src_msg.chat_id:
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
# 4. BOT COMMANDS & AUTO/MANUAL EVENT HANDLERS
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
            f"<b>Delete Old Post:</b> <code>{'YES' if DELETE_OLD_POST else 'NO'}</code>\n\n"
            f"<b>Manual Commands:</b>\n"
            f"• Forward any video/file here to rename & re-upload\n"
            f"• <code>/auto on</code> or <code>/auto off</code> — Toggle auto channel renamer\n"
            f"• <code>/batch -100123456 10 50</code> — Batch rename channel range\n"
            f"• <code>/stopbatch</code> — Stop active batch scan",
            parse_mode="html",
        )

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

    @bot.on(events.NewMessage(pattern=r"^/batch\s+(-?\d+)\s+(\d+)\s+(\d+)$"))
    async def cmd_batch(ev):
        global BATCH_CANCEL
        if ev.sender_id not in ADMIN_IDS:
            return
        src_client = reader or bot
        cid = int(ev.pattern_match.group(1))
        s_id = int(ev.pattern_match.group(2))
        e_id = int(ev.pattern_match.group(3))
        if e_id < s_id or (e_id - s_id) > 250:
            return await ev.reply("⚠️ Range must be 1 to 250 messages.")

        BATCH_CANCEL = False
        st = await ev.reply(f"🔍 Scanning channel <code>{cid}</code> messages <code>{s_id}..{e_id}</code>...", parse_mode="html")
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

        await st.edit(f"✅ <b>Batch Finished</b>\nRenamed & re-uploaded: <b>{done}</b>\nSkipped: <b>{skipped}</b>", parse_mode="html")

    # MANUAL MODE: Admin forwards a file or sends custom filename reply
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
        await ev.reply(
            f"🎬 <b>Ready to Rename & Re-upload</b>\n"
            f"<b>Old:</b> <code>{info['file_name']}</code>\n"
            f"<b>New:</b> <code>{new_fn}</code>\n"
            f"<b>Target:</b> <code>{target_cid}</code>\n"
            f"<b>Thumbnail:</b> THE BACKROOM (320×320)",
            parse_mode="html",
            buttons=[
                [Button.inline("✅ Rename & Re-upload", data=f"ren_go:{pkey}".encode())],
                [Button.inline("✏️ Custom Name", data=f"ren_ed:{pkey}".encode()), Button.inline("❌ Cancel", data=f"ren_no:{pkey}".encode())],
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
            return await ev.edit("✏️ Send the clean movie/series title now (e.g. <code>The Odyssey 2026</code>):", parse_mode="html")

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

    # AUTO MODE: Watches storage channels for dirty filenames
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
        log.info("Auto-renaming %s -> %s in %s", info["file_name"], new_fn, ev.chat_id)
        await process_and_reupload(bot, ev.message, ev.chat_id, new_fn, delete_old=DELETE_OLD_POST)

    log.info("THE BACKROOM Renamer Bot running (AUTO_MODE=%s)...", AUTO_MODE)
    await bot.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
