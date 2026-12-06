import argparse
import asyncio
import hashlib
import json
import random
import re
import shutil
import subprocess
from pathlib import Path

import config
import resolvers
import uploader


def load_state() -> set[str]:
    p = Path(config.STATE_FILE)
    if p.exists():
        try:
            return set(json.loads(p.read_text()))
        except Exception:
            return set()
    return set()


def save_state(done_keys: set[str]):
    Path(config.STATE_FILE).write_text(json.dumps(sorted(done_keys)[-5000:], indent=2))


def dedup_key(filename: str, size: int) -> str:
    norm = re.sub(r"[^a-z0-9]+", "", filename.lower())
    return hashlib.sha1(f"{norm}:{size // (1024 * 1024)}".encode()).hexdigest()[:16]


def is_html_file(path: Path) -> bool:
    if path.stat().st_size >= 2 * 1024 * 1024:
        return False
    try:
        head = path.read_bytes()[:512].lstrip().lower()
        return head.startswith((b"<!doctype html", b"<html", b"<head", b"<script"))
    except OSError:
        return False


def download_entry(entry: dict, work_dir: Path) -> Path | None:
    """Downloads via megatools, gdown (Google Drive), or aria2c (16 connections)."""
    work_dir.mkdir(parents=True, exist_ok=True)
    host = entry["host"]
    url = entry["download_url"]
    declared_size = int(entry.get("size") or 0)
    fname = entry.get("filename") or ""
    is_archive = Path(fname).suffix.lower() in config.ARCHIVE_EXTS

    if declared_size > 0:
        cap = config.MAX_ARCHIVE_SIZE_BYTES if is_archive else config.MAX_FILE_SIZE_BYTES
        if declared_size > cap:
            print(f"[skip] Too large ({declared_size / (1024**3):.2f} GB > limit): {fname or url}")
            return None

    if host == "mega":
        mega_url = re.sub(r"^https?://", "https://", url.strip(), flags=re.IGNORECASE)
        cmd = ["megatools", "dl", "--no-progress", "--path", str(work_dir), mega_url]
        if not shutil.which("megatools"):
            cmd = ["megadl", "--no-progress", "--path", str(work_dir), mega_url]
        print(f"[download] megatools -> {mega_url}")
        res = subprocess.run(cmd)
        if res.returncode != 0:
            print(f"[error] megatools failed for {mega_url}")
            return None
        files = [p for p in work_dir.rglob("*") if p.is_file()]
        files.sort(key=lambda p: p.stat().st_size, reverse=True)
        return files[0] if files else None

    if host in ("gdrive", "google_drive") or "drive.google.com" in url.lower():
        if "/folders/" in url.lower():
            cmd = ["gdown", "--folder", "--remaining-ok", url]
        else:
            m_id = re.search(r"(?:/file/d/|/d/|[?&]id=)([A-Za-z0-9_-]{15,})", url)
            target = f"https://drive.google.com/uc?id={m_id.group(1)}" if m_id else url
            cmd = ["gdown", target]
        print(f"[download] gdown -> {url}")
        res = subprocess.run(cmd, cwd=str(work_dir))
        if res.returncode != 0:
            print(f"[error] gdown exited {res.returncode}")
            return None
        files = [p for p in work_dir.rglob("*") if p.is_file()]
        if not files:
            return None
        files.sort(key=lambda p: p.stat().st_size, reverse=True)
        top_file = files[0]
        if is_html_file(top_file):
            print(f"[error] Google Drive returned an HTML page instead of media for {url}")
            top_file.unlink(missing_ok=True)
            return None
        return top_file

    cmd = [
        "aria2c",
        "-x", "16", "-s", "16", "-k", "1M",
        "--max-tries=4",
        "--retry-wait=5",
        "--file-allocation=none",
        "--content-disposition-default-utf8=true",
        "--auto-file-name-renaming=false",
        "--summary-interval=15",
        "-d", str(work_dir),
    ]
    for k, v in (entry.get("headers") or {}).items():
        cmd.extend(["--header", f"{k}: {v}"])
    if fname:
        safe_fn = re.sub(r"[/\\?%*:|\"<>]", "_", fname)
        cmd.extend(["-o", safe_fn])
    cmd.append(url)

    print(f"[download] aria2c -> {fname or url}")
    res = subprocess.run(cmd)
    if res.returncode != 0:
        print(f"[error] aria2c exited {res.returncode}")
        return None

    files = [p for p in work_dir.iterdir() if p.is_file() and not p.name.endswith(".aria2")]
    if not files:
        return None
    files.sort(key=lambda p: p.stat().st_size, reverse=True)
    top_file = files[0]
    if is_html_file(top_file):
        print(f"[error] Got HTML/captcha page instead of video for {url}")
        top_file.unlink(missing_ok=True)
        return None
    return top_file


def unpack_if_archive(downloaded: Path, extract_dir: Path) -> list[Path]:
    """Returns list of verified video paths, extracting archives and deleting the archive immediately."""
    ext = downloaded.suffix.lower()
    if ext in config.VIDEO_EXTS:
        return [downloaded]

    if ext in config.ARCHIVE_EXTS:
        if downloaded.stat().st_size > config.MAX_ARCHIVE_SIZE_BYTES:
            print(f"[skip] Archive exceeds safe 14GB disk guard: {downloaded.name}")
            downloaded.unlink(missing_ok=True)
            return []
        extract_dir.mkdir(parents=True, exist_ok=True)
        print(f"[extract] Unpacking {downloaded.name}...")
        res = subprocess.run(["7z", "x", "-y", f"-o{extract_dir}", str(downloaded)], capture_output=True)
        downloaded.unlink(missing_ok=True)
        if res.returncode != 0:
            print(f"[error] 7z failed on {downloaded.name}")
            return []
        vids = [
            p for p in sorted(extract_dir.rglob("*"))
            if p.is_file()
            and p.suffix.lower() in config.VIDEO_EXTS
            and "sample" not in p.name.lower()
            and p.stat().st_size >= config.MIN_VIDEO_SIZE_BYTES
        ]
        return vids

    print(f"[skip] Unsupported file type: {downloaded.name}")
    downloaded.unlink(missing_ok=True)
    return []


async def process_url(
    client,
    raw_url: str,
    done_keys: set[str],
    channel_override: str,
    quality_filters: list[str],
    custom_title: str,
    max_files: int,
    uploaded_counter: list[int],
):
    raw_url = re.sub(r"^https?://", "https://", (raw_url or "").strip(), flags=re.IGNORECASE)
    if not raw_url:
        return

    if "pahe.plus" in raw_url.lower():
        print(
            f"[skip] {raw_url} is a pahe.plus hCaptcha gate. "
            "Pass the final VF / GD / Mega / Pixeldrain link after solving the captcha."
        )
        return

    meta_hint = {"title": custom_title, "year": None, "genres": [], "tags": []}
    download_entries = []

    if "pahe." in raw_url.lower():
        print(f"[pahe] Parsing post: {raw_url}")
        parsed = resolvers.parse_pahe_post(raw_url, quality_filters)
        meta_hint.update({
            "title": custom_title or parsed["title"],
            "year": parsed["year"],
            "genres": parsed["genres"],
            "tags": parsed["tags"],
        })
        if not parsed["mirrors"]:
            print(
                f"[warn] No direct Pixeldrain/Gofile/Mega links found on {raw_url}. "
                "If links are behind a rotating ad-shortener, paste the resolved mirror link directly."
            )
            return
        for m in parsed["mirrors"]:
            resolved = resolvers.resolve_mirror_url(m["url"])
            if resolved:
                download_entries.extend(resolved)
                break
    else:
        download_entries = resolvers.resolve_mirror_url(raw_url)

    if not download_entries:
        print(f"[warn] Could not resolve downloadable files from: {raw_url}")
        return

    base_work = Path(config.DOWNLOAD_DIR)
    for entry in download_entries:
        if uploaded_counter[0] >= max_files:
            print(f"[limit] Reached max_files={max_files} for this run.")
            return

        if entry.get("filename") and entry.get("size"):
            dk = dedup_key(entry["filename"], entry["size"])
            if dk in done_keys:
                print(f"[dedup] Already uploaded: {entry['filename']}")
                continue

        job_dir = base_work / f"job_{random.randint(1000, 9999)}"
        extract_dir = job_dir / "extracted"
        try:
            downloaded = download_entry(entry, job_dir)
            if not downloaded or not downloaded.exists():
                continue

            videos = unpack_if_archive(downloaded, extract_dir)
            for vid in videos:
                if uploaded_counter[0] >= max_files:
                    break
                fsize = vid.stat().st_size
                if fsize > config.MAX_FILE_SIZE_BYTES:
                    print(f"[skip] Over 2 GB Telegram Free limit ({fsize / (1024**3):.2f} GB): {vid.name}")
                    vid.unlink(missing_ok=True)
                    continue
                if fsize < config.MIN_VIDEO_SIZE_BYTES:
                    vid.unlink(missing_ok=True)
                    continue

                dk = dedup_key(vid.name, fsize)
                if dk in done_keys:
                    print(f"[dedup] Already uploaded: {vid.name}")
                    vid.unlink(missing_ok=True)
                    continue

                probe = uploader.probe_video(vid)
                if not probe:
                    print(f"[skip] Invalid/corrupt video (ffprobe failed): {vid.name}")
                    vid.unlink(missing_ok=True)
                    continue

                vcodec = str(
                    probe.get("vcodec") or probe.get("video_codec") or probe.get("codec") or ""
                ).lower()
                if "av1" in vcodec:
                    print(f"[skip] Excluded AV1 video: {vid.name}")
                    vid.unlink(missing_ok=True)
                    continue

                ch_key, ch_id = config.pick_channel(
                    title=meta_hint["title"] or vid.stem,
                    filename=vid.name,
                    genres=meta_hint["genres"],
                    tags=meta_hint["tags"],
                    year=meta_hint["year"],
                    override_key=channel_override,
                )
                print(f"[route] {vid.name} -> {ch_key} ({ch_id})")

                msg_id = await uploader.upload_video(
                    client, ch_id, vid, probe, custom_title=meta_hint["title"]
                )
                print(f"[done] Uploaded to {ch_key} | msg_id={msg_id}")

                done_keys.add(dk)
                save_state(done_keys)
                uploaded_counter[0] += 1

                vid.unlink(missing_ok=True)

                if uploaded_counter[0] < max_files:
                    pause = random.randint(config.UPLOAD_DELAY_MIN, config.UPLOAD_DELAY_MAX)
                    print(f"[pace] Sleeping {pause}s...")
                    await asyncio.sleep(pause)
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)


async def run():
    ap = argparse.ArgumentParser(description="Standalone Telegram Cloud Leecher")
    ap.add_argument("--urls", default="", help="Space/comma/newline separated URLs")
    ap.add_argument("--channel", default="AUTO", help="Channel key override or AUTO")
    ap.add_argument("--quality", default="1080p,720p", help="Comma-separated quality filter")
    ap.add_argument("--title", default="", help="Optional custom display title")
    ap.add_argument("--max-files", type=int, default=10, help="Max files per run")
    ap.add_argument("--pahe-feed", type=int, default=0, help="If >0, scan latest N Pahe posts")
    args = ap.parse_args()

    url_list = [u.strip() for u in re.split(r"[\s,]+", args.urls or "") if u.strip()]
    if args.pahe_feed > 0:
        try:
            url_list.extend(resolvers.fetch_pahe_latest_posts(args.pahe_feed))
        except Exception as exc:
            print(f"[warn] Pahe feed fetch failed: {exc}")

    if not url_list:
        print("No URLs provided. Pass --urls or --pahe-feed.")
        return

    quality_filters = [q.strip() for q in args.quality.split(",") if q.strip()]
    done_keys = load_state()
    uploaded_counter = [0]

    client = await uploader.create_client()
    try:
        for u in url_list:
            if uploaded_counter[0] >= args.max_files:
                break
            await process_url(
                client,
                u,
                done_keys,
                args.channel,
                quality_filters,
                args.title,
                args.max_files,
                uploaded_counter,
            )
    finally:
        await client.disconnect()
        shutil.rmtree(config.DOWNLOAD_DIR, ignore_errors=True)
        print(f"\nRun complete. Total uploaded: {uploaded_counter[0]} file(s).")


if __name__ == "__main__":
    asyncio.run(run())
