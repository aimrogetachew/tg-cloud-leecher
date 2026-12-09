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

DEFAULT_QUEUE_FILE = "queue.json"
STATUS_FILE = "queue_status.json"


def load_state() -> set[str]:
    p = Path(config.STATE_FILE)
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return set(str(x) for x in data)
        except Exception:
            return set()
    return set()


def save_state(done_keys: set[str]):
    p = Path(config.STATE_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(sorted(done_keys)[-10000:], indent=2), encoding="utf-8")


def load_queue_items(queue_file: str, queue_json: str) -> list[dict]:
    raw_items: list[dict] = []
    if queue_json and queue_json.strip():
        try:
            parsed = json.loads(queue_json)
            if isinstance(parsed, list):
                raw_items = parsed
        except Exception as exc:
            print(f"[warn] Failed to parse --queue-json: {exc}")
    else:
        qp = Path(queue_file)
        if qp.exists():
            try:
                parsed = json.loads(qp.read_text(encoding="utf-8"))
                if isinstance(parsed, list):
                    raw_items = parsed
            except Exception as exc:
                print(f"[warn] Failed to parse {queue_file}: {exc}")

    normalized: list[dict] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue

        urls_raw = item.get("urls") or []
        if isinstance(urls_raw, str):
            urls = [u.strip() for u in re.split(r"[\s,]+", urls_raw) if u.strip()]
        elif isinstance(urls_raw, list):
            urls = [str(u).strip() for u in urls_raw if str(u).strip()]
        else:
            urls = []

        qual_raw = item.get("quality")
        if isinstance(qual_raw, list):
            qual_list = [str(q).strip() for q in qual_raw if str(q).strip()]
        elif isinstance(qual_raw, str) and qual_raw.strip():
            qual_list = [q.strip() for q in qual_raw.split(",") if q.strip()]
        else:
            qual_list = ["1080p", "720p"]

        try:
            item_cap = max(1, int(item.get("max_files") or 10))
        except (TypeError, ValueError):
            item_cap = 10

        normalized.append(
            {
                "title": str(item.get("title") or "").strip(),
                "urls": urls,
                "quality": qual_list or ["1080p", "720p"],
                "channel": str(item.get("channel") or "AUTO").strip() or "AUTO",
                "max_files": item_cap,
            }
        )

    return normalized


def save_queue_items(queue_file: str, remaining_items: list[dict]):
    qp = Path(queue_file)
    qp.parent.mkdir(parents=True, exist_ok=True)
    qp.write_text(json.dumps(remaining_items, indent=2, ensure_ascii=False), encoding="utf-8")


def write_status(has_more: bool, remaining_series: int, total_uploaded: int):
    Path(STATUS_FILE).write_text(
        json.dumps(
            {
                "has_more": has_more,
                "remaining_series": remaining_series,
                "total_uploaded": total_uploaded,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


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
    """Downloads via megatools, gdown (Google Drive), or aria2c (16 connections, fail-fast)."""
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
        try:
            res = subprocess.run(cmd, timeout=120)
        except subprocess.TimeoutExpired:
            print(f"[warn] megatools timed out after 120s (likely Mega 509 quota) for {mega_url}")
            return None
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
        "-x", "16",
        "-s", "16",
        "-k", "1M",
        "--min-split-size=1M",
        "--connect-timeout=15",
        "--timeout=30",
        "--lowest-speed-limit=200K",
        "--max-tries=3",
        "--retry-wait=3",
        "--file-allocation=none",
        "--content-disposition-default-utf8=true",
        "--auto-file-name-renaming=false",
        "--summary-interval=20",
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
    """Returns list of verified video paths, extracting archives with multi-threading and deleting immediately."""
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
        res = subprocess.run(
            ["7z", "x", "-y", "-mmt=on", f"-o{extract_dir}", str(downloaded)],
            capture_output=True,
        )
        downloaded.unlink(missing_ok=True)
        if res.returncode != 0:
            print(f"[error] 7z failed on {downloaded.name}")
            return []
        vids = [
            p
            for p in sorted(extract_dir.rglob("*"))
            if p.is_file()
            and p.suffix.lower() in config.VIDEO_EXTS
            and "sample" not in p.name.lower()
            and p.stat().st_size >= config.MIN_VIDEO_SIZE_BYTES
        ]
        return vids

    print(f"[skip] Unsupported file type: {downloaded.name}")
    downloaded.unlink(missing_ok=True)
    return []


def resolve_url_candidates(
    raw_url: str, quality_filters: list[str], custom_title: str
) -> tuple[dict, list[list[dict]]]:
    """
    Returns (meta_hint, mirror_groups) where mirror_groups is a list of fallback mirror entry lists.
    """
    meta_hint = {"title": custom_title, "year": None, "genres": [], "tags": []}
    mirror_groups: list[list[dict]] = []

    if "pahe." in raw_url.lower():
        print(f"[pahe] Parsing post: {raw_url}")
        parsed = resolvers.parse_pahe_post(raw_url, quality_filters)
        meta_hint.update(
            {
                "title": custom_title or parsed["title"],
                "year": parsed["year"],
                "genres": parsed["genres"],
                "tags": parsed["tags"],
            }
        )
        if not parsed["mirrors"]:
            print(
                f"[warn] No direct Pixeldrain/Gofile/Mega links found on {raw_url}. "
                "If links are behind a rotating ad-shortener, paste the resolved mirror link directly."
            )
            return meta_hint, []

        host_rank = {
            "pixeldrain": 0,
            "direct": 1,
            "http": 1,
            "gofile": 2,
            "gdrive": 3,
            "google_drive": 3,
            "mega": 4,
        }
        sorted_mirrors = sorted(
            parsed["mirrors"],
            key=lambda m: host_rank.get(str(m.get("host", "")).lower(), 5),
        )
        for m in sorted_mirrors:
            resolved = resolvers.resolve_mirror_url(m["url"])
            if resolved:
                mirror_groups.append(resolved)
    else:
        resolved = resolvers.resolve_mirror_url(raw_url)
        if resolved:
            mirror_groups.append(resolved)

    return meta_hint, mirror_groups


async def download_producer(
    queue: asyncio.Queue,
    url_list: list[str],
    done_keys: set[str],
    quality_filters: list[str],
    custom_title: str,
    channel_override: str,
    max_files: int,
    stop_event: asyncio.Event,
):
    """Background worker that resolves, downloads, unpacks, and probes while uploads run in parallel."""
    base_work = Path(config.DOWNLOAD_DIR)
    queued_count = 0

    try:
        for raw_url in url_list:
            if stop_event.is_set() or queued_count >= max_files:
                break

            clean_url = re.sub(r"^https?://", "https://", (raw_url or "").strip(), flags=re.IGNORECASE)
            if not clean_url:
                continue

            if "pahe.plus" in clean_url.lower():
                print(
                    f"[skip] {clean_url} is a pahe.plus hCaptcha gate. "
                    "Pass the final VF / GD / Mega / Pixeldrain link after solving the captcha."
                )
                continue

            meta_hint, mirror_groups = await asyncio.to_thread(
                resolve_url_candidates, clean_url, quality_filters, custom_title
            )
            if not mirror_groups:
                print(f"[warn] Could not resolve downloadable files from: {clean_url}")
                continue

            for group_idx, entries in enumerate(mirror_groups):
                if stop_event.is_set() or queued_count >= max_files:
                    break

                group_had_success = False
                for entry in entries:
                    if stop_event.is_set() or queued_count >= max_files:
                        break

                    if entry.get("filename") and entry.get("size"):
                        dk = dedup_key(entry["filename"], entry["size"])
                        if dk in done_keys:
                            print(f"[dedup] Already uploaded: {entry['filename']}")
                            group_had_success = True
                            continue

                    job_dir = base_work / f"job_{random.randint(1000, 99999)}"
                    extract_dir = job_dir / "extracted"

                    downloaded = await asyncio.to_thread(download_entry, entry, job_dir)
                    if not downloaded or not downloaded.exists():
                        shutil.rmtree(job_dir, ignore_errors=True)
                        continue

                    group_had_success = True
                    videos = await asyncio.to_thread(unpack_if_archive, downloaded, extract_dir)
                    if not videos:
                        shutil.rmtree(job_dir, ignore_errors=True)
                        continue

                    valid_items = []
                    for vid in videos:
                        if queued_count + len(valid_items) >= max_files:
                            vid.unlink(missing_ok=True)
                            continue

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

                        probe = await asyncio.to_thread(uploader.probe_video, vid)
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

                        valid_items.append((vid, dk, probe))

                    if not valid_items:
                        shutil.rmtree(job_dir, ignore_errors=True)
                        continue

                    for idx, (vid, dk, probe) in enumerate(valid_items):
                        if stop_event.is_set() or queued_count >= max_files:
                            vid.unlink(missing_ok=True)
                            continue
                        is_last_in_job = idx == len(valid_items) - 1
                        await queue.put(
                            (vid, dk, probe, meta_hint, channel_override, job_dir if is_last_in_job else None)
                        )
                        queued_count += 1

                if group_had_success:
                    break
                if group_idx + 1 < len(mirror_groups):
                    print("[fallback] Primary mirror failed, trying next mirror...")
    finally:
        await queue.put(None)


async def upload_consumer(
    client,
    queue: asyncio.Queue,
    done_keys: set[str],
    max_files: int,
    uploaded_counter: list[int],
    new_uploads_counter: list[int],
    stop_event: asyncio.Event,
):
    """Uploads ready videos from the queue while the next video downloads concurrently."""
    while True:
        item = await queue.get()
        if item is None:
            queue.task_done()
            break

        vid, dk, probe, meta_hint, channel_override, cleanup_dir = item
        try:
            if uploaded_counter[0] >= max_files:
                stop_event.set()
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
            new_uploads_counter[0] += 1

            if uploaded_counter[0] >= max_files:
                stop_event.set()
            elif not queue.empty() or not stop_event.is_set():
                pause = random.randint(config.UPLOAD_DELAY_MIN, config.UPLOAD_DELAY_MAX)
                if pause > 0:
                    print(f"[pace] Sleeping {pause}s (next download continues in background)...")
                    await asyncio.sleep(pause)
        finally:
            vid.unlink(missing_ok=True)
            if cleanup_dir is not None:
                shutil.rmtree(cleanup_dir, ignore_errors=True)
            queue.task_done()


async def run():
    ap = argparse.ArgumentParser(description="Standalone Telegram Cloud Leecher")
    ap.add_argument("--urls", default="", help="Space/comma/newline separated URLs")
    ap.add_argument("--queue-file", default=DEFAULT_QUEUE_FILE, help="Path to JSON series queue file")
    ap.add_argument("--queue-json", default="", help="Inline JSON array of series queue items")
    ap.add_argument("--channel", default="AUTO", help="Channel key override or AUTO")
    ap.add_argument("--quality", default="1080p,720p", help="Comma-separated quality filter")
    ap.add_argument("--title", default="", help="Optional custom display title")
    ap.add_argument("--max-files", type=int, default=10, help="Max files per run")
    ap.add_argument("--pahe-feed", type=int, default=0, help="If >0, scan latest N Pahe posts")
    args = ap.parse_args()

    cli_urls = [u.strip() for u in re.split(r"[\s,]+", args.urls or "") if u.strip()]
    queue_items = load_queue_items(args.queue_file, args.queue_json)

    if cli_urls:
        if args.pahe_feed > 0:
            try:
                cli_urls.extend(resolvers.fetch_pahe_latest_posts(args.pahe_feed))
            except Exception as exc:
                print(f"[warn] Pahe feed fetch failed: {exc}")
        using_series_queue = False
        queue_items = [
            {
                "title": args.title,
                "urls": cli_urls,
                "quality": [q.strip() for q in args.quality.split(",") if q.strip()] or ["1080p", "720p"],
                "channel": args.channel,
                "max_files": args.max_files,
            }
        ]
    else:
        using_series_queue = len(queue_items) > 0
        if not using_series_queue:
            fallback_urls: list[str] = []
            if args.pahe_feed > 0:
                try:
                    fallback_urls.extend(resolvers.fetch_pahe_latest_posts(args.pahe_feed))
                except Exception as exc:
                    print(f"[warn] Pahe feed fetch failed: {exc}")

            if not fallback_urls:
                print("No URLs or queue items provided. Paste URLs in the workflow input or queue.json.")
                write_status(False, 0, 0)
                return

            queue_items = [
                {
                    "title": args.title,
                    "urls": fallback_urls,
                    "quality": [q.strip() for q in args.quality.split(",") if q.strip()] or ["1080p", "720p"],
                    "channel": args.channel,
                    "max_files": args.max_files,
                }
            ]

    done_keys = load_state()
    total_uploaded = 0
    new_uploads = [0]
    remaining_items = list(queue_items)

    client = await uploader.create_client()
    try:
        for idx, series_item in enumerate(queue_items):
            if total_uploaded >= args.max_files:
                break

            budget_left = args.max_files - total_uploaded
            series_cap = min(series_item["max_files"], budget_left)
            s_title = series_item["title"] or args.title
            s_quality = series_item["quality"]
            s_channel = series_item["channel"] if series_item["channel"] != "AUTO" else args.channel
            s_urls = series_item["urls"]

            print(
                f"\n[queue] Starting series {idx + 1}/{len(queue_items)}: "
                f"{s_title or '(untitled)'} | quality={s_quality} | cap={series_cap}"
            )

            series_uploaded = [0]
            q: asyncio.Queue = asyncio.Queue(maxsize=2)
            stop_event = asyncio.Event()

            producer_task = asyncio.create_task(
                download_producer(
                    q,
                    s_urls,
                    done_keys,
                    s_quality,
                    s_title,
                    s_channel,
                    series_cap,
                    stop_event,
                )
            )
            consumer_task = asyncio.create_task(
                upload_consumer(
                    client,
                    q,
                    done_keys,
                    series_cap,
                    series_uploaded,
                    new_uploads,
                    stop_event,
                )
            )
            await asyncio.gather(producer_task, consumer_task)
            total_uploaded += series_uploaded[0]

            if using_series_queue:
                if series_uploaded[0] < series_cap:
                    remaining_items = [it for it in remaining_items if it is not series_item]
                else:
                    print(
                        f"[queue] Series '{s_title or '(untitled)'}' reached batch cap "
                        f"({series_uploaded[0]}/{series_cap}); keeping in queue for next batch."
                    )
                save_queue_items(args.queue_file, remaining_items)
    finally:
        await client.disconnect()
        shutil.rmtree(config.DOWNLOAD_DIR, ignore_errors=True)
        if using_series_queue:
            save_queue_items(args.queue_file, remaining_items)
            has_more = len(remaining_items) > 0
            remaining_count = len(remaining_items)
        else:
            has_more = total_uploaded >= args.max_files and new_uploads[0] > 0
            remaining_count = 1 if has_more else 0
        write_status(has_more, remaining_count, total_uploaded)

    print(
        f"\nRun complete. Total uploaded: {total_uploaded} file(s) | "
        f"Remaining series in queue: {remaining_count} | has_more={has_more}"
    )


if __name__ == "__main__":
    asyncio.run(run())

