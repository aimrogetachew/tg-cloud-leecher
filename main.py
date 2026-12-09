import argparse
import asyncio
import json
import os
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

from telethon import TelegramClient
from telethon.sessions import StringSession

from config import (
    ARCHIVE_EXTS,
    DOWNLOAD_DIR,
    MAX_ARCHIVE_SIZE_BYTES,
    MAX_FILE_SIZE_BYTES,
    MIN_VIDEO_SIZE_BYTES,
    STATE_FILE,
    TG_API_HASH,
    TG_API_ID,
    TG_SESSION,
    UPLOAD_DELAY_MAX,
    UPLOAD_DELAY_MIN,
    VIDEO_EXTS,
    pick_channel,
)


def log(msg: str) -> None:
    print(msg, flush=True)


def load_state(path: str) -> dict:
    p = Path(path)
    if not p.exists():
        return {"uploaded": []}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("uploaded"), list):
            return data
    except Exception as exc:
        log(f"[warn] Failed reading state file {path}: {exc}")
    return {"uploaded": []}


def save_state(path: str, state: dict) -> None:
    p = Path(path)
    p.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def parse_urls(raw_urls: str, queue_file: str = "queue.json") -> list[dict]:
    items: list[dict] = []
    if raw_urls and raw_urls.strip():
        parts = [u.strip() for u in re.split(r"[\s,]+", raw_urls.strip()) if u.strip()]
        for u in parts:
            items.append({"url": u})

    q_path = Path(queue_file)
    if q_path.exists():
        try:
            q_data = json.loads(q_path.read_text(encoding="utf-8"))
            if isinstance(q_data, list):
                for entry in q_data:
                    if isinstance(entry, str) and entry.strip():
                        items.append({"url": entry.strip()})
                    elif isinstance(entry, dict) and entry.get("url"):
                        items.append(entry)
        except Exception as exc:
            log(f"[warn] Could not parse {queue_file}: {exc}")
    return items


def normalize_url(url: str) -> str:
    u = url.strip()
    m = re.match(r"^https?://pixeldrain\.com/u/([A-Za-z0-9_-]+)$", u)
    if m:
        return f"https://pixeldrain.com/api/file/{m.group(1)}"
    return u


def is_html_file(path: Path) -> bool:
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            return False
        head = path.read_bytes()[:512].lower()
        return b"<!doctype html" in head or b"<html" in head
    except Exception:
        return False


def download_with_aria2(url: str, out_dir: Path) -> Path | None:
    target_url = normalize_url(url)
    log(f"[download] aria2c -> {target_url}")
    cmd = [
        "aria2c",
        "--dir",
        str(out_dir),
        "--max-connection-per-server=8",
        "--split=8",
        "--min-split-size=10M",
        "--max-tries=8",
        "--retry-wait=5",
        "--timeout=120",
        "--connect-timeout=30",
        "--lowest-speed-limit=50K",
        "--auto-file-renaming=false",
        "--allow-overwrite=true",
        "--user-agent=Mozilla/5.0",
        target_url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        log(f"[error] aria2c exited {proc.returncode}")
        if proc.stderr:
            log(proc.stderr.strip().splitlines()[-1])
        return None

    files = sorted(
        [p for p in out_dir.iterdir() if p.is_file() and not p.name.endswith(".aria2")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not files:
        return None
    chosen = files[0]
    if is_html_file(chosen):
        log(f"[warn] Downloaded HTML instead of binary for {url}, removing.")
        chosen.unlink(missing_ok=True)
        return None
    return chosen


def download_with_megatools(url: str, out_dir: Path, timeout_sec: int = 600) -> Path | None:
    if shutil.which("megatools") is None:
        log("[warn] megatools not installed.")
        return None
    before = {p.name for p in out_dir.iterdir() if p.is_file()}
    log(f"[download] megatools -> {url}")
    try:
        proc = subprocess.run(
            ["megatools", "dl", "--path", str(out_dir), url],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        log(f"[warn] megatools timed out after {timeout_sec}s (likely Mega 509 quota) for {url}")
        return None

    if proc.returncode != 0:
        log(f"[error] megatools exited {proc.returncode}")
        return None

    new_files = [
        p for p in out_dir.iterdir()
        if p.is_file() and p.name not in before and not p.name.endswith(".aria2")
    ]
    new_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return new_files[0] if new_files else None


def download_entry(url: str, out_dir: Path) -> Path | None:
    out_dir.mkdir(parents=True, exist_ok=True)
    if "mega.nz/" in url or "mega.co.nz/" in url:
        return download_with_megatools(url, out_dir)
    return download_with_aria2(url, out_dir)


def unpack_if_archive(file_path: Path) -> list[Path]:
    ext = file_path.suffix.lower()
    if ext not in ARCHIVE_EXTS:
        return [file_path]

    size = file_path.stat().st_size
    if size > MAX_ARCHIVE_SIZE_BYTES:
        gb = size / (1024 ** 3)
        limit_gb = MAX_ARCHIVE_SIZE_BYTES / (1024 ** 3)
        log(f"[skip] Too large ({gb:.2f} GB > {limit_gb:.2f} GB limit): {file_path.name}")
        file_path.unlink(missing_ok=True)
        return []

    extract_dir = file_path.parent / f"extracted_{file_path.stem}"
    extract_dir.mkdir(parents=True, exist_ok=True)
    log(f"[extract] Unpacking {file_path.name}...")
    proc = subprocess.run(
        ["7z", "x", "-y", f"-o{extract_dir}", str(file_path)],
        capture_output=True,
        text=True,
    )
    file_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        log(f"[error] 7z failed on {file_path.name} (code {proc.returncode})")
        shutil.rmtree(extract_dir, ignore_errors=True)
        return []

    videos = sorted(
        [p for p in extract_dir.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS],
        key=lambda p: p.name.lower(),
    )
    return videos


async def upload_videos(
    client: TelegramClient,
    candidates: list[Path],
    state: dict,
    title_hint: str,
    channel_override: str,
    max_files: int,
) -> int:
    uploaded_set = set(state.get("uploaded", []))
    uploaded_count = 0

    for vid in candidates:
        if uploaded_count >= max_files:
            break
        if not vid.exists():
            continue

        size = vid.stat().st_size
        if size < MIN_VIDEO_SIZE_BYTES:
            log(f"[skip] Too small (<15 MB): {vid.name}")
            vid.unlink(missing_ok=True)
            continue
        if size > MAX_FILE_SIZE_BYTES:
            log(f"[skip] Exceeds Telegram size guard: {vid.name}")
            vid.unlink(missing_ok=True)
            continue

        dedup_key = vid.name
        if dedup_key in uploaded_set:
            log(f"[dedup] Already uploaded: {vid.name}")
            vid.unlink(missing_ok=True)
            continue

        ch_key, ch_id = pick_channel(
            title=title_hint or vid.stem,
            filename=vid.name,
            override_key=channel_override,
        )
        log(f"[upload] {vid.name} -> {ch_key} ({ch_id})")
        await client.send_file(
            ch_id,
            file=str(vid),
            caption=vid.stem,
            supports_streaming=True,
        )
        uploaded_set.add(dedup_key)
        state["uploaded"] = sorted(uploaded_set)
        save_state(STATE_FILE, state)
        uploaded_count += 1
        log(f"[done] Uploaded to {ch_key}: {vid.name}")

        vid.unlink(missing_ok=True)
        if uploaded_count < max_files:
            delay = random.randint(UPLOAD_DELAY_MIN, UPLOAD_DELAY_MAX)
            await asyncio.sleep(delay)

    return uploaded_count


async def run() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--urls", default="")
    parser.add_argument("--channel", default="AUTO")
    parser.add_argument("--quality", default="720p")
    parser.add_argument("--title", default="")
    parser.add_argument("--max-files", type=int, default=10)
    parser.add_argument("--batch", type=int, default=1)
    parser.add_argument("--max-batches", type=int, default=5)
    parser.add_argument("--queue-file", default="queue.json")
    args = parser.parse_args()

    if not TG_API_ID or not TG_API_HASH or not TG_SESSION:
        raise RuntimeError("Missing TG_API_ID, TG_API_HASH, or TG_SESSION in environment.")

    work_dir = Path(DOWNLOAD_DIR)
    shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    state = load_state(STATE_FILE)
    entries = parse_urls(args.urls, args.queue_file)
    if not entries:
        log("No URLs or queue items provided.")
        log("Run complete. Total uploaded: 0 file(s) | Remaining series in queue: 0 | has_more=False")
        return

    total_uploaded = 0
    async with TelegramClient(StringSession(TG_SESSION), TG_API_ID, TG_API_HASH) as client:
        me = await client.get_me()
        log(f"[telegram] Logged in as @{getattr(me, 'username', None) or me.id}")

        for idx, entry in enumerate(entries, start=1):
            if total_uploaded >= args.max_files:
                break
            raw_url = entry.get("url", "").strip()
            if not raw_url:
                continue
            item_title = entry.get("title") or args.title or unquote(Path(urlparse(raw_url).path).stem)
            item_channel = entry.get("channel") or args.channel

            downloaded = download_entry(raw_url, work_dir)
            if not downloaded:
                continue

            if downloaded.suffix.lower() in ARCHIVE_EXTS:
                media_files = unpack_if_archive(downloaded)
            elif downloaded.suffix.lower() in VIDEO_EXTS:
                media_files = [downloaded]
            else:
                log(f"[skip] Unsupported file type: {downloaded.name}")
                downloaded.unlink(missing_ok=True)
                continue

            remaining_cap = args.max_files - total_uploaded
            uploaded_now = await upload_videos(
                client=client,
                candidates=media_files,
                state=state,
                title_hint=item_title,
                channel_override=item_channel,
                max_files=remaining_cap,
            )
            total_uploaded += uploaded_now

    shutil.rmtree(work_dir, ignore_errors=True)
    has_more = total_uploaded >= args.max_files and args.batch < args.max_batches
    log(
        f"Run complete. Total uploaded: {total_uploaded} file(s) | "
        f"Remaining series in queue: 0 | has_more={has_more}"
    )


if __name__ == "__main__":
    asyncio.run(run())
