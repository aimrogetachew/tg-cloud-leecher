"""tg-cloud-leecher v3 - Pahe/Mega-first, quality-aware, pipelined.

 download (Mega/HTTP/GDrive)  ->  pick best quality per episode  ->  upload (uploader.py)
 The producer downloads the next file WHILE the consumer uploads the current one.

queue.json items (all optional keys except a link):
  "https://mega.nz/..."                                   plain link
  {"title": "Oppenheimer (2023)", "urls": {"1080p": "MEGA", "720p": "MEGA"}}
  {"title": "Show", "season": 1, "channel": "ANIME", "quality": "1080p,720p",
   "episodes": [{"ep": 1, "urls": {"1080p": "MEGA", "720p": "MEGA"}}, {"ep": 2, "url": "MEGA"}]}
  {"title": "Show", "urls": {"1080p": "MEGA_SEASON_FOLDER", "720p": "MEGA_SEASON_FOLDER"}}
  {"post": "https://pahe.ink/...", "channel": "AUTO"}     genres/year (+ links if the page exposes them)
--urls accepts links, or labelled links:  1080p=https://mega.nz/...  720p=https://mega.nz/...

Env (all optional): MEGA_USER, MEGA_PASS (own quota instead of the shared runner IP),
  MAX_RUNTIME_MIN=75, MIN_FREE_GB=3, MEGA_STALL_SEC=240, PREFETCH=2,
  PAHE_LOOKUP=1, PAHE_API, NOTIFY_CHAT=me (or 'off'), GITHUB_STEP_SUMMARY.
"""
from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import random
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path

from config import (
    ARCHIVE_EXTS,
    DOWNLOAD_DIR,
    MAX_ARCHIVE_SIZE_BYTES,
    MAX_FILE_SIZE_BYTES,
    MIN_VIDEO_SIZE_BYTES,
    STATE_FILE,
    UPLOAD_DELAY_MAX,
    UPLOAD_DELAY_MIN,
    VIDEO_EXTS,
    pick_channel,
)
from uploader import create_client, probe_video, upload_video

try:
    from resolvers import SESSION, parse_pahe_post, resolve_mirror_url
except Exception:  # curl_cffi / bs4 missing -> Pahe helpers disabled
    SESSION = parse_pahe_post = resolve_mirror_url = None


def _env_num(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


MEGA_USER = os.environ.get("MEGA_USER", "").strip()
MEGA_PASS = os.environ.get("MEGA_PASS", "").strip()
MAX_RUNTIME_MIN = _env_num("MAX_RUNTIME_MIN", 75)
MIN_FREE_BYTES = int(_env_num("MIN_FREE_GB", 3) * 1024 ** 3)
STALL_SEC = int(_env_num("MEGA_STALL_SEC", 240))
PREFETCH = max(1, int(_env_num("PREFETCH", 2)))
JOB_PARALLEL = max(0, int(_env_num("JOB_PARALLEL", 0)))   # links downloaded at once; 0 = no limit (disk-gated)
DL_RESERVE = int(_env_num("DL_RESERVE_GB", 2) * 1024 ** 3)   # disk reserved per in-flight download
_INFLIGHT = 0
PAHE_LOOKUP = os.environ.get("PAHE_LOOKUP", "1").strip().lower() not in ("0", "false", "no", "off")
PAHE_API = os.environ.get("PAHE_API", "").strip() or "https://pahe.ink/wp-json/wp/v2/posts"
NOTIFY_CHAT = os.environ.get("NOTIFY_CHAT", "").strip() or "me"
ARIA_CONN = 16
MAX_ATTEMPTS = 3
LEGACY = "LEGACY"
QUOTA_RE = re.compile(r"\b509\b|quota|bandwidth limit|transfer limit|EOVERQUOTA|over limit", re.I)
STATE_LISTS = ("uploaded", "episodes", "done_urls", "failed")
_ids = count(1)
_META_CACHE: dict = {}


def log(msg: str) -> None:
    print(msg, flush=True)


class MegaQuota(Exception):
    """Mega refused/stalled (509, quota, hung transfer)."""


# ======================================================================= state
def load_state(path: str) -> dict:
    state: dict = {}
    p = Path(path)
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                state = data
        except Exception as exc:
            log(f"[warn] Failed reading state file {path}: {exc}")
    for k in STATE_LISTS:
        if not isinstance(state.get(k), list):
            state[k] = []
    if not isinstance(state.get("attempts"), dict):
        state["attempts"] = {}
    return state


def save_state(path: str, state: dict) -> None:
    Path(path).write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


# ======================================================================= release / quality parsing
_RES_RE = re.compile(r"(?<!\d)(2160|1440|1080|720|576|480|360)[pP](?![A-Za-z])")
_DIM_RE = re.compile(r"\d{3,4}\s?[xX]\s?(2160|1440|1080|720|576|480|360)(?!\d)")
_EP_PATTERNS = [
    re.compile(r"[Ss](\d{1,2})\s*[Ee](\d{1,4})"),
    re.compile(r"(?<![A-Za-z0-9])(?:Episode|Ep|E)[ ._-]?(\d{1,4})(?![0-9])"),
    re.compile(r"\s-\s(\d{1,4})(?:v\d)?(?=[\s.\[(_]|$)"),
]
_TAGS_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:2160p|1440p|1080p|720p|576p|480p|360p|WEB[-. ]?DL|WEB[-. ]?Rip|BluRay|"
    r"BDRip|BRRip|HDRip|HDTV|DVDRip|REMUX|x26[45]|H[. ]?26[45]|HEVC|10bit|AMZN|NF|DSNP|PSA|Pahe)"
    r"(?![A-Za-z0-9])",
    re.I,
)


def norm_quality(label: str) -> str | None:
    m = re.search(r"(\d{3,4})", label or "")
    if m:
        return f"{int(m.group(1))}p"
    if (label or "").strip().lower() in ("4k", "uhd"):
        return "2160p"
    return None


def parse_prefs(raw: str) -> list[str]:
    out: list[str] = []
    for part in re.split(r"[\s,]+", raw or ""):
        q = norm_quality(part)
        if q and q not in out:
            out.append(q)
    return out or ["1080p", "720p"]


def detect_quality(text: str) -> str | None:
    m = _RES_RE.search(text) or _DIM_RE.search(text)
    if m:
        return f"{m.group(1)}p"
    if re.search(r"(?<![A-Za-z0-9])(4k|uhd)(?![A-Za-z0-9])", text, re.I):
        return "2160p"
    return None


def quality_rank(q: str | None, prefs: list[str]) -> int:
    """Lower = better: preferred (in order) < unknown < other (closest resolution first)."""
    if q in prefs:
        return prefs.index(q)
    if q is None:
        return 50
    return 100 + abs(int(q[:-1]) - int(prefs[0][:-1]))


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _strip_ext(name: str) -> str:
    p = Path(name)
    return p.stem if p.suffix.lower() in (VIDEO_EXTS | ARCHIVE_EXTS) else name


def parse_episode(name: str):
    for i, pat in enumerate(_EP_PATTERNS):
        m = pat.search(name)
        if m:
            if i == 0:
                return int(m.group(1)), int(m.group(2)), m.start()
            return 1, int(m.group(1)), m.start()
    return None


def parse_release(name: str) -> tuple[str, int | None]:
    """'Oppenheimer.2023.1080p.WEB-DL.x265-PSA.mkv' -> ('Oppenheimer', 2023)."""
    stem = _strip_ext(name)
    cut = _TAGS_RE.search(stem)
    head = stem[: cut.start()] if cut else stem
    ep = parse_episode(head)
    if ep:
        head = head[: ep[2]]
    years = list(re.finditer(r"(?<!\d)((?:19|20)\d{2})(?!\d)", head))
    year = None
    if years and years[-1].start() > 0:
        year = int(years[-1].group(1))
        head = head[: years[-1].start()]
    title = re.sub(r"[._\-\[\]()]+", " ", head)
    return re.sub(r"\s+", " ", title).strip(), year


def make_key(base: str, season: int, ep: int) -> str:
    base = re.sub(r"[\[(][^\])]*[\])]", "", base)
    return f"{slugify(base)}|s{season:02d}e{ep:04d}"


def episode_key(series_title: str, filename: str, ep_hint) -> str | None:
    parsed = parse_episode(filename)
    if parsed:
        season, ep, start = parsed
        return make_key(series_title or filename[:start], season, ep)
    if ep_hint:
        return make_key(series_title or _strip_ext(filename), *ep_hint)
    return None


def content_key(title_hint: str, fname: str, ep_hint) -> str:
    k = episode_key(title_hint, fname, ep_hint)
    if k:
        return k
    t, y = parse_release(fname)
    if t and y:
        return f"movie|{slugify(t)}{y}"
    return "file|" + slugify(_RES_RE.sub("", _strip_ext(fname)))


def title_key(title: str, ep_hint) -> str | None:
    """Key known BEFORE downloading (explicit title + ep, or movie title with a year)."""
    if not title:
        return None
    if ep_hint:
        return make_key(title, *ep_hint)
    t, y = parse_release(title)
    return f"movie|{slugify(t)}{y}" if (t and y) else None


def choose(cands: list, prefs, title, ep_hint, seen_keys: set, done_files: set) -> list:
    """One candidate per episode/movie: best quality, skipping what is already uploaded."""
    groups: dict[str, list] = {}
    for cand in cands:
        key = content_key(title, Path(cand[0]).name, ep_hint)
        groups.setdefault(key, []).append(cand)
    picked = []
    for key in sorted(groups):
        if key in seen_keys:
            continue
        best = min(
            groups[key],
            key=lambda c: quality_rank(detect_quality(Path(c[0]).name) or detect_quality(c[0]), prefs),
        )
        if Path(best[0]).name in done_files:
            continue
        picked.append((key, best))
    return picked


def parse_ep_hint(job: dict):
    if job.get("ep") is None:
        return None
    digits = re.sub(r"\D", "", str(job["ep"]))
    if not digits:
        return None
    season = re.sub(r"\D", "", str(job.get("season") or ""))
    return int(season or 1), int(digits)


# ======================================================================= queue / jobs
def _variants(obj: dict) -> dict[str, str]:
    urls = obj.get("urls")
    out: dict[str, str] = {}
    if isinstance(urls, dict):
        for k, v in urls.items():
            if str(v).strip():
                out[str(k)] = str(v).strip()
    elif isinstance(urls, list):
        for u in urls:
            if str(u).strip():
                out[detect_quality(str(u)) or f"any{len(out)}"] = str(u).strip()
    elif obj.get("url"):
        u = str(obj["url"]).strip()
        out[detect_quality(u) or "any"] = u
    return out


def load_queue(path: str):
    p = Path(path)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else None
    except Exception as exc:
        log(f"[warn] Could not parse {path}: {exc}")
        return None


def build_jobs(raw_urls: str, queue: list) -> tuple[list[dict], set]:
    jobs: list[dict] = []
    invalid: set = set()
    for tok in [x for x in re.split(r"[\s,]+", (raw_urls or "").strip()) if x]:
        m = re.match(r"^(\d{3,4}p?|4k)=(https?://.+)$", tok, re.I)
        label, url = (norm_quality(m.group(1)), m.group(2)) if m else (detect_quality(tok), tok)
        jobs.append({"variants": {label or "any": url}, "_ref": None})

    keys = ("title", "channel", "quality", "season", "post")
    for qi, entry in enumerate(queue):
        if isinstance(entry, str):
            entry = {"url": entry}
        if not isinstance(entry, dict):
            invalid.add((qi, None))
            continue
        base = {k: entry.get(k) for k in keys}
        eps = entry.get("episodes")
        if isinstance(eps, list):
            for ei, ep in enumerate(eps):
                if isinstance(ep, str):
                    ep = {"url": ep}
                v = _variants(ep) if isinstance(ep, dict) else {}
                if not v:
                    invalid.add((qi, ei))
                    continue
                jobs.append({**base, "variants": v, "ep": ep.get("ep"), "_ref": (qi, ei)})
        else:
            v = _variants(entry)
            if not v and not entry.get("post"):
                invalid.add((qi, None))
                continue
            jobs.append({**base, "variants": v, "ep": entry.get("ep"), "_ref": (qi, None)})
    return jobs, invalid


def remaining_queue(queue: list, finished: set) -> list:
    out = []
    for qi, entry in enumerate(queue):
        if isinstance(entry, dict) and isinstance(entry.get("episodes"), list):
            left = [e for ei, e in enumerate(entry["episodes"]) if (qi, ei) not in finished]
            if left:
                out.append({**entry, "episodes": left})
        elif (qi, None) not in finished:
            out.append(entry)
    return out


# ======================================================================= models
@dataclass
class Remote:
    kind: str                      # mega | gdrive | http
    url: str
    name: str = ""
    headers: dict = field(default_factory=dict)


@dataclass
class JobCtx:
    job: dict
    title: str = ""
    prefs: list = field(default_factory=list)
    channel: str = "AUTO"
    ep_hint: tuple | None = None
    variants: list = field(default_factory=list)       # [(quality_label, url)] best first
    route_title: str = ""
    year: int | None = None
    genres: list = field(default_factory=list)
    tags: list = field(default_factory=list)
    meta_done: bool = False
    url: str | None = None
    pending: int = 0
    sealed: bool = False
    ok: bool = True
    dl_failed: bool = False
    cut_off: bool = False
    deferred: bool = False
    nothing: bool = False
    settled: bool = False


@dataclass
class Work:
    key: str
    path: Path
    ctx: JobCtx


@dataclass
class Run:
    args: argparse.Namespace
    state: dict
    client: object
    work_dir: Path
    q: asyncio.Queue
    deadline: float
    finished: set = field(default_factory=set)
    done_eps: set = field(default_factory=set)
    done_files: set = field(default_factory=set)
    seen_keys: set = field(default_factory=set)
    results: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    planned: int = 0
    uploaded: int = 0
    stop: str | None = None
    mega_blocked: bool = False
    producer_done: bool = False
    unfinished_cli: bool = False

    def time_up(self) -> bool:
        return time.time() > self.deadline


def make_ctx(job: dict, args) -> JobCtx:
    title = (job.get("title") or args.title or "").strip()
    prefs = parse_prefs(job.get("quality") or args.quality)
    ranked = sorted(job["variants"].items(), key=lambda kv: quality_rank(norm_quality(kv[0]), prefs))
    t0, y0 = parse_release(title) if title else ("", None)
    return JobCtx(
        job=job, title=title, prefs=prefs, channel=job.get("channel") or args.channel,
        ep_hint=parse_ep_hint(job), variants=[(norm_quality(k) or "", u) for k, u in ranked],
        route_title=t0 or title, year=y0,
    )


# ======================================================================= remote listing / download
def is_mega(url: str) -> bool:
    low = url.lower()
    return "mega.nz/" in low or "mega.co.nz/" in low


def is_mega_folder(url: str) -> bool:
    return "/folder/" in url or "#F!" in url


def mega_auth() -> list[str]:
    return ["--username", MEGA_USER, "--password", MEGA_PASS] if MEGA_USER and MEGA_PASS else []


def mega_list(url: str) -> list[Remote] | None:
    """List a Mega folder WITHOUT downloading, so only the wanted files cost quota."""
    if shutil.which("megatools") is None:
        return None
    try:
        proc = subprocess.run(
            ["megatools", "ls", "-R", "-e", *mega_auth(), url],
            capture_output=True, text=True, timeout=180,
        )
    except Exception as exc:
        log(f"[warn] megatools ls failed: {exc!r}")
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
        log(f"[warn] megatools ls gave nothing ({tail[0]}); falling back to full folder download")
        return None
    out = []
    for line in proc.stdout.splitlines():
        m = re.search(r"https?://mega\.(?:nz|co\.nz)/\S+", line)
        if not m:
            continue
        path = (line[: m.start()] + line[m.end():]).strip().lstrip("/")
        if Path(path).suffix.lower() in (VIDEO_EXTS | ARCHIVE_EXTS):
            out.append(Remote("mega", m.group(0), name=path))
    return out or None


def list_remote(url: str):
    """-> list[Remote] | LEGACY | None. Runs in a thread."""
    low = url.lower()
    if is_mega(low):
        if is_mega_folder(url):
            return mega_list(url) or LEGACY
        return [Remote("mega", url)]
    if "drive.google.com" in low or "docs.google.com" in low:
        return [Remote("gdrive", url)]
    if resolve_mirror_url is None:
        return [Remote("http", url)]
    try:
        items = resolve_mirror_url(url)
    except Exception as exc:
        log(f"[warn] resolver failed for {url}: {exc!r}")
        items = []
    if not items:
        return [Remote("http", url)]
    return [
        Remote("http", i["download_url"], i.get("filename") or "", i.get("headers") or {})
        for i in items
    ]


def _dir_bytes(d: Path) -> int:
    total = 0
    for p in d.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def mega_download(url: str, dest: Path, total_timeout: int = 3000) -> bool:
    """megatools with stall detection: a hung transfer almost always means Mega quota."""
    if shutil.which("megatools") is None:
        log("[warn] megatools not installed.")
        return False
    dest.mkdir(parents=True, exist_ok=True)
    logfile = dest.parent / f"{dest.name}.log"
    for attempt in (1, 2):
        log(f"[download] megatools -> {url}")
        with open(logfile, "wb") as lf:
            proc = subprocess.Popen(
                ["megatools", "dl", "--path", str(dest), *mega_auth(), url], stdout=lf, stderr=lf
            )
            start = last_t = time.time()
            last = -1
            while proc.poll() is None:
                time.sleep(10)
                size = _dir_bytes(dest)
                if size != last:
                    last, last_t = size, time.time()
                elif time.time() - last_t > STALL_SEC:
                    proc.kill()
                    proc.wait()
                    raise MegaQuota(f"no progress for {STALL_SEC}s")
                if time.time() - start > total_timeout:
                    proc.kill()
                    proc.wait()
                    raise MegaQuota("download timeout")
        tail = logfile.read_bytes()[-4000:].decode("utf-8", "ignore")
        logfile.unlink(missing_ok=True)
        if proc.returncode == 0:
            return True
        if QUOTA_RE.search(tail):
            raise MegaQuota("quota / 509")
        log(f"[error] megatools exited {proc.returncode}: {tail.strip().splitlines()[-1:]}")
        time.sleep(20)
    return False


def http_download(r: Remote, dest: Path) -> bool:
    dest.mkdir(parents=True, exist_ok=True)
    log(f"[download] aria2c -> {r.url}")
    cmd = [
        "aria2c", "--dir", str(dest),
        f"--max-connection-per-server={ARIA_CONN}", f"--split={ARIA_CONN}",
        "--min-split-size=5M", "--file-allocation=none", "--console-log-level=warn",
        "--summary-interval=0", "--max-tries=8", "--retry-wait=5", "--timeout=120",
        "--connect-timeout=30", "--lowest-speed-limit=50K", "--auto-file-renaming=false",
        "--allow-overwrite=true", "--user-agent=Mozilla/5.0",
    ]
    for k, v in (r.headers or {}).items():
        cmd.append(f"--header={k}: {v}")
    if r.name:
        cmd += ["--out", re.sub(r'[\\/:*?"<>|]+', "_", Path(r.name).name)]
    cmd.append(r.url)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3000)
    except subprocess.TimeoutExpired:
        log("[warn] aria2c timed out")
        return False
    if proc.returncode != 0:
        log(f"[error] aria2c exited {proc.returncode}: {(proc.stderr or '').strip().splitlines()[-1:]}")
        return False
    return True


def gdrive_download(url: str, dest: Path) -> bool:
    dest.mkdir(parents=True, exist_ok=True)
    if shutil.which("gdown") is None:
        log("[warn] gdown not installed.")
        return False
    cmd = ["gdown", "--fuzzy", url, "-O", str(dest) + "/"]
    if "/folders/" in url:
        cmd = ["gdown", "--folder", url, "-O", str(dest) + "/"]
    log(f"[download] gdown -> {url}")
    return subprocess.run(cmd, capture_output=True, text=True, timeout=3000).returncode == 0


def _is_html(path: Path) -> bool:
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            return False
        head = path.read_bytes()[:512].lower()
        return b"<!doctype html" in head or b"<html" in head
    except Exception:
        return False


def collect_files(dest: Path) -> list[Path]:
    files = []
    for p in sorted(dest.rglob("*")):
        if not p.is_file() or p.name.startswith(".") or p.name.endswith(".aria2"):
            continue
        if _is_html(p):
            log(f"[warn] got an HTML page instead of a file: {p.name}")
            p.unlink(missing_ok=True)
            continue
        files.append(p)
    return files


def download_remote(r: Remote, dest: Path) -> list[Path]:
    if r.kind == "mega":
        ok = mega_download(r.url, dest)
    elif r.kind == "gdrive":
        ok = gdrive_download(r.url, dest)
    else:
        ok = http_download(r, dest)
    return collect_files(dest) if ok else []


# ======================================================================= archives
def list_archive_videos(archive: Path) -> list[str]:
    proc = subprocess.run(["7z", "l", "-slt", "-spd", str(archive)], capture_output=True, text=True)
    if proc.returncode != 0 or "----------" not in proc.stdout:
        return []
    names = []
    for block in proc.stdout.split("----------", 1)[1].split("\n\n"):
        info = dict(l.split(" = ", 1) for l in block.splitlines() if " = " in l)
        p = info.get("Path")
        if p and info.get("Folder", "-") != "+" and Path(p).suffix.lower() in VIDEO_EXTS:
            names.append(p)
    return names


def extract_selected(archive: Path, dest: Path, names: list[str]) -> bool:
    dest.mkdir(parents=True, exist_ok=True)
    cmd = ["7z", "x", "-y", "-spd", "-bso0", "-bsp0", f"-o{dest}", str(archive), *names]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        log(f"[error] 7z failed on {archive.name} (code {proc.returncode})")
        return False
    return True


def extract_all(archive: Path) -> list[Path]:
    dest = archive.parent / f"x_{archive.stem}"
    ok = extract_selected(archive, dest, [])
    archive.unlink(missing_ok=True)
    if not ok:
        shutil.rmtree(dest, ignore_errors=True)
        return []
    return sorted(p for p in dest.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS)


def gather_candidates(files: list[Path], base: Path) -> list[tuple]:
    """-> [(display_path, source_file, inner_name_or_None)]"""
    cands: list[tuple] = []
    for f in files:
        ext = f.suffix.lower()
        rel = str(f.relative_to(base))
        if ext in VIDEO_EXTS:
            cands.append((rel, f, None))
        elif ext in ARCHIVE_EXTS:
            if f.stat().st_size > MAX_ARCHIVE_SIZE_BYTES:
                log(f"[skip] Archive too large: {f.name}")
                f.unlink(missing_ok=True)
                continue
            names = list_archive_videos(f)
            if names:
                cands += [(n, f, n) for n in names]
            else:
                cands += [(str(p.relative_to(base)), p, None) for p in extract_all(f)]
        else:
            log(f"[skip] Unsupported file type: {f.name}")
            f.unlink(missing_ok=True)
    return cands


def materialize(picked: list, cands: list) -> list[tuple[str, Path]]:
    """Extract only the chosen files; delete everything else."""
    chosen = {id(c) for _, c in picked}
    for c in cands:
        if c[2] is None and id(c) not in chosen:
            c[1].unlink(missing_ok=True)
    out: dict[str, Path] = {}
    wanted: dict[Path, list[tuple[str, str]]] = {}
    for key, (_, src, inner) in picked:
        if inner is None:
            out[key] = src
        else:
            wanted.setdefault(src, []).append((key, inner))
    for archive, entries in wanted.items():
        dest = archive.parent / f"x_{archive.stem}"
        if extract_selected(archive, dest, [n for _, n in entries]):
            for key, n in entries:
                p = dest / n
                if p.exists():
                    out[key] = p
    for c in cands:
        if c[2] is not None:
            c[1].unlink(missing_ok=True)
    return [(k, out[k]) for k, _ in picked if k in out]


def expand_download(files: list[Path], base: Path, ctx: JobCtx, seen: set, done_files: set):
    cands = gather_candidates(files, base)
    picked = choose(cands, ctx.prefs, ctx.title, ctx.ep_hint, seen, done_files)
    return materialize(picked, cands)


# ======================================================================= Pahe metadata
def pahe_lookup(title: str, year: int | None) -> dict | None:
    """Best-effort genre/tag lookup through Pahe's WordPress API (improves AUTO routing)."""
    key = (slugify(title), year)
    if key in _META_CACHE:
        return _META_CACHE[key]
    meta = None
    try:
        r = SESSION.get(
            PAHE_API,
            params={"search": f"{title} {year or ''}".strip(), "per_page": 5, "_embed": 1},
            timeout=10,
        )
        if r.ok:
            for post in r.json():
                ptitle = html.unescape(re.sub(r"<[^>]+>", "", (post.get("title") or {}).get("rendered", "")))
                if slugify(title) not in slugify(ptitle) or (year and str(year) not in ptitle):
                    continue
                terms = (post.get("_embedded") or {}).get("wp:term") or []

                def names(grp):
                    return [t.get("name", "") for t in grp if isinstance(t, dict)]

                meta = {
                    "genres": names(terms[0]) if terms else [],
                    "tags": names(terms[1]) if len(terms) > 1 else [],
                    "year": year,
                }
                break
    except Exception as exc:
        log(f"[warn] Pahe lookup failed for {title}: {exc!r}")
    _META_CACHE[key] = meta
    return meta


async def ensure_meta(ctx: JobCtx, filename: str) -> None:
    if ctx.meta_done:
        return
    ctx.meta_done = True
    t, y = parse_release(filename)
    ctx.year = ctx.year or y
    ctx.route_title = ctx.route_title or t
    meta = None
    try:
        post = ctx.job.get("post")
        if post and parse_pahe_post:
            meta = await asyncio.to_thread(parse_pahe_post, post, [])
        elif PAHE_LOOKUP and SESSION is not None and t and not ctx.ep_hint and parse_episode(filename) is None:
            meta = await asyncio.to_thread(pahe_lookup, t, ctx.year)
    except Exception as exc:
        log(f"[warn] metadata lookup failed: {exc!r}")
    if meta:
        ctx.genres = list(meta.get("genres") or [])
        ctx.tags = list(meta.get("tags") or [])
        ctx.year = ctx.year or meta.get("year")
        if ctx.genres:
            log(f"[meta] {ctx.route_title}: genres={ctx.genres[:4]} year={ctx.year}")


# ======================================================================= producer (download side)
async def reserve_disk(run: Run) -> None:
    """Disk gate: with unlimited parallel downloads, only start one if its worst-case size still fits."""
    global _INFLIGHT
    for _ in range(360):
        free = shutil.disk_usage(run.work_dir).free
        if _INFLIGHT == 0 or free - _INFLIGHT * DL_RESERVE >= MIN_FREE_BYTES + DL_RESERVE:
            break
        await asyncio.sleep(10)
    _INFLIGHT += 1


def release_disk(*_a) -> None:
    global _INFLIGHT
    _INFLIGHT = max(0, _INFLIGHT - 1)


async def wait_for_disk(run: Run) -> None:
    for _ in range(60):
        if shutil.disk_usage(run.work_dir).free >= MIN_FREE_BYTES:
            return
        await asyncio.sleep(10)


async def enqueue_items(run: Run, ctx: JobCtx, items: list, has_next: bool) -> bool:
    """Queue downloaded files for upload. Returns True if a file was too big and another link exists."""
    too_big = False
    for key, path in items:
        if not path.exists():
            continue
        if path.stat().st_size > MAX_FILE_SIZE_BYTES:
            gb = path.stat().st_size / 1024 ** 3
            log(f"[skip] {path.name} is {gb:.2f} GB (> Telegram limit)")
            path.unlink(missing_ok=True)
            too_big = too_big or has_next
            continue
        if not key.startswith("file|"):
            run.seen_keys.add(key)
        ctx.pending += 1
        run.planned += 1
        await run.q.put(Work(key, path, ctx))
    return too_big


def pick_room(run: Run, ctx: JobCtx, picked_all: list) -> list:
    room = max(0, run.args.max_files - run.planned)
    if len(picked_all) > room:
        ctx.cut_off = True
        run.stop = run.stop or "cap"
    return picked_all[:room]


async def run_variant(run: Run, ctx: JobCtx, label: str, url: str, has_next: bool) -> str:
    """-> 'handled' (stop trying links) | 'next' (try the next quality/link)."""
    if is_mega(url) and run.mega_blocked:
        ctx.deferred = True
        return "handled"
    remotes = await asyncio.to_thread(list_remote, url)
    if remotes is None:
        return "next"
    jdir = run.work_dir / f"job_{next(_ids)}"

    if remotes == LEGACY:                                   # could not list: download the whole folder
        if run.args.dry_run:
            log(f"[dry-run] could not list {url}; a real run would download the whole folder")
            return "handled"
        await reserve_disk(run)
        ddir = jdir / "all"
        try:
            files = await asyncio.to_thread(lambda: (mega_download(url, ddir), collect_files(ddir))[1])
        finally:
            release_disk()
        if not files:
            ctx.dl_failed = True
            return "next"
        cands = await asyncio.to_thread(gather_candidates, files, ddir)
        picked = pick_room(
            run, ctx, choose(cands, ctx.prefs, ctx.title, ctx.ep_hint, run.seen_keys, run.done_files)
        )
        for key, c in picked:
            log(f"[pick] {key.split('|')[-1]} -> {Path(c[0]).name}")
        items = await asyncio.to_thread(materialize, picked, cands)
        await enqueue_items(run, ctx, items, False)
        return "handled"

    if not remotes:
        return "next"

    if len(remotes) == 1 and not remotes[0].name:           # single Mega file: name known only after download
        targets = [remotes[0]]
    else:
        cands = [(r.name, r, None) for r in remotes]
        picked_all = choose(cands, ctx.prefs, ctx.title, ctx.ep_hint, run.seen_keys, run.done_files)
        if not picked_all:
            log(f"[dedup] everything in {url} is already uploaded")
            return "handled"
        picked = pick_room(run, ctx, picked_all)
        for key, c in picked:
            q = detect_quality(Path(c[0]).name) or detect_quality(c[0]) or "?"
            log(f"[pick] {key.split('|')[-1]} -> {Path(c[0]).name} ({q})")
        targets = [c[1] for _, c in picked]

    if run.args.dry_run:
        return "handled"

    oversize = False
    dl_tasks: dict[int, tuple] = {}      # idx -> (asyncio task, download dir)

    async def start_dl(i: int) -> None:
        if i >= len(targets) or i in dl_tasks:
            return
        await reserve_disk(run)
        d = jdir / f"d{next(_ids)}"
        t = asyncio.create_task(asyncio.to_thread(download_remote, targets[i], d))
        t.add_done_callback(release_disk)
        dl_tasks[i] = (t, d)

    try:
        for i, r in enumerate(targets):
            if run.planned >= run.args.max_files:
                ctx.cut_off = True
                run.stop = run.stop or "cap"
                break
            if run.time_up():
                ctx.cut_off = True
                run.stop = run.stop or "time"
                break
            await start_dl(i)
            # overlap the NEXT non-Mega download with this one (Mega stays serial: extra streams only burn quota)
            nxt = i + 1
            if nxt < len(targets) and targets[nxt].kind != "mega" and run.planned + 2 <= run.args.max_files:
                await start_dl(nxt)
            task, ddir = dl_tasks.pop(i)
            files = await task
            if not files:
                ctx.ok = False
                continue
            items = await asyncio.to_thread(expand_download, files, ddir, ctx, run.seen_keys, run.done_files)
            oversize = await enqueue_items(run, ctx, items, has_next) or oversize
    finally:
        for task, _d in dl_tasks.values():
            task.cancel()

    if ctx.pending == 0 and not ctx.cut_off and (oversize or not ctx.ok):
        if not ctx.ok:
            ctx.dl_failed = True
        ctx.ok = True
        return "next"
    return "handled"


async def prepare_job(run: Run, ctx: JobCtx) -> None:
    pre = title_key(ctx.title, ctx.ep_hint)
    if pre and pre in run.seen_keys:
        log(f"[dedup] already uploaded: {ctx.title}")
        return
    if not ctx.variants and ctx.job.get("post") and parse_pahe_post:
        post = await asyncio.to_thread(parse_pahe_post, ctx.job["post"], [])
        variants: dict[str, str] = {}
        for m in post.get("mirrors", []):
            variants.setdefault(detect_quality(m.get("label", "")) or "any", m["url"])
        ranked = sorted(variants.items(), key=lambda kv: quality_rank(norm_quality(kv[0]), ctx.prefs))
        ctx.variants = [(norm_quality(k) or "", u) for k, u in ranked]
    if not ctx.variants:
        ctx.nothing = True
        return

    log(f"[job] {ctx.title or ctx.variants[0][1]} | quality: {' > '.join(ctx.prefs)}")
    for i, (label, url) in enumerate(ctx.variants):
        if url in run.state["done_urls"]:
            log(f"[dedup] link already processed: {url}")
            ctx.url = url
            return
        ctx.url = url
        outcome = await run_variant(run, ctx, label, url, has_next=i < len(ctx.variants) - 1)
        if outcome == "handled":
            return
    if ctx.dl_failed:
        ctx.ok = False          # transient: retried on the next run (max 3 attempts)
    else:
        ctx.nothing = True      # nothing usable at all


def settle(run: Run, ctx: JobCtx) -> None:
    if ctx.settled or not ctx.sealed or ctx.pending > 0 or run.args.dry_run:
        return
    ctx.settled = True
    st, ref = run.state, ctx.job["_ref"]
    if ctx.deferred:
        outcome = "deferred"
    elif ctx.nothing:
        outcome = "failed"
    elif ctx.cut_off:
        outcome = "partial"
    elif not ctx.ok:
        outcome = "retry"
    else:
        outcome = "done"

    urls = [u for _, u in ctx.variants]
    if outcome == "retry":
        key = ctx.url or (urls[0] if urls else "")
        n = int(st["attempts"].get(key, 0)) + 1
        st["attempts"][key] = n
        if n >= MAX_ATTEMPTS:
            outcome = "failed"
    if outcome == "done":
        if ctx.url:
            st["done_urls"] = sorted(set(st["done_urls"]) | {ctx.url})
    elif outcome == "failed":
        st["failed"] = sorted(set(st["failed"]) | set(urls))
        run.errors.append(f"gave up: {ctx.title or (urls[0] if urls else '?')}")
        log(f"[failed] giving up on {ctx.title or urls[:1]}")
    if outcome in ("done", "failed") and ref is not None:
        run.finished.add(ref)
    if outcome not in ("done", "failed") and ref is None:
        run.unfinished_cli = True
    save_state(STATE_FILE, st)


async def producer(run: Run, jobs: list[dict]) -> None:
    """Runs up to JOB_PARALLEL jobs (links) at once; uploads still go out one by one."""
    async def handle(job: dict) -> None:
        reason = "cap" if run.planned >= run.args.max_files else ("time" if run.time_up() else None)
        if reason:
            run.stop = run.stop or reason
            run.unfinished_cli = run.unfinished_cli or job["_ref"] is None
            return
        ctx = make_ctx(job, run.args)
        try:
            await prepare_job(run, ctx)
        except MegaQuota as exc:
            run.mega_blocked = True
            ctx.deferred = True
            log(f"[mega] {exc} - Mega paused for this run (links stay in the queue)")
        except Exception as exc:
            log(f"[error] job crashed: {exc!r}")
            ctx.ok = False
        ctx.sealed = True
        settle(run, ctx)

    async def worker(jq: asyncio.Queue) -> None:
        while True:
            try:
                job = jq.get_nowait()
            except asyncio.QueueEmpty:
                return
            await handle(job)

    try:
        jq: asyncio.Queue = asyncio.Queue()
        for job in jobs:
            jq.put_nowait(job)
        n = max(1, len(jobs) if JOB_PARALLEL <= 0 else min(JOB_PARALLEL, len(jobs)))
        log(f"[run] downloading {n} link(s) in parallel")
        await asyncio.gather(*(worker(jq) for _ in range(n)))
    finally:
        run.producer_done = True
        await run.q.put(None)


# ======================================================================= consumer (upload side)
async def upload_work(run: Run, w: Work) -> bool:
    ctx, path = w.ctx, w.path
    size = path.stat().st_size
    name = path.name
    if size < MIN_VIDEO_SIZE_BYTES:
        log(f"[skip] too small: {name}")
        path.unlink(missing_ok=True)
        return True
    if name in run.done_files or w.key in run.done_eps:
        log(f"[dedup] already uploaded: {name}")
        path.unlink(missing_ok=True)
        return True

    meta = await asyncio.to_thread(probe_video, path)
    if not meta:
        log(f"[skip] not a valid/complete video: {name}")
        path.unlink(missing_ok=True)
        return False

    await ensure_meta(ctx, name)
    ch_key, ch_id = pick_channel(
        title=ctx.route_title or path.stem, filename=name, genres=ctx.genres,
        tags=ctx.tags, year=ctx.year, override_key=ctx.channel,
    )
    log(f"[upload] {name} -> {ch_key} ({size / 1024 ** 2:.0f} MB)")
    msg_id = await upload_video(run.client, ch_id, path, meta, ctx.title)

    run.done_files.add(name)
    if not w.key.startswith("file|"):
        run.done_eps.add(w.key)
    run.state["uploaded"] = sorted(run.done_files)
    run.state["episodes"] = sorted(k for k in run.done_eps if not k.startswith("file|"))
    save_state(STATE_FILE, run.state)
    run.uploaded += 1
    run.results.append({"name": name, "channel": ch_key, "mb": int(size / 1024 ** 2), "id": msg_id})
    log(f"[done] {name} -> {ch_key} (msg {msg_id})")
    path.unlink(missing_ok=True)
    return True


async def consumer(run: Run) -> None:
    while True:
        w = await run.q.get()
        if w is None:
            break
        ok = False
        try:
            ok = await upload_work(run, w)
        except Exception as exc:
            log(f"[error] upload failed for {w.path.name}: {exc!r}")
            run.errors.append(f"{w.path.name}: {exc!r}"[:200])
            w.path.unlink(missing_ok=True)
        w.ctx.pending -= 1
        if not ok:
            w.ctx.ok = False
        settle(run, w.ctx)
        if ok and not (run.producer_done and run.q.empty()):
            await asyncio.sleep(random.randint(UPLOAD_DELAY_MIN, UPLOAD_DELAY_MAX))


# ======================================================================= reports
def build_report(run: Run, remaining: int) -> str:
    lines = [f"Uploaded {run.uploaded} file(s) | queue left: {remaining}"]
    if run.stop:
        lines.append(f"Stopped early: {run.stop} (more to do)")
    if run.mega_blocked:
        lines.append("Mega quota/stall hit. Retry in a few hours, or set MEGA_USER/MEGA_PASS secrets.")
    lines += [f"- {r['name']} -> {r['channel']} ({r['mb']} MB)" for r in run.results[:25]]
    lines += [f"! {e}" for e in run.errors[:10]]
    return "\n".join(lines)


async def finish(run: Run, remaining: int, has_more: bool) -> None:
    report = build_report(run, remaining)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        md = "## Leech run\n" + "\n".join(
            l if l.startswith(("- ", "! ")) else f"- {l}" for l in report.splitlines()
        )
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(md + "\n")
    Path("queue_status.json").write_text(
        json.dumps({
            "has_more": has_more, "uploaded": run.uploaded, "remaining": remaining,
            "stop": run.stop, "mega_blocked": run.mega_blocked,
        }),
        encoding="utf-8",
    )
    if (
        run.client is not None
        and NOTIFY_CHAT.lower() not in ("off", "0", "false", "no")
        and (run.uploaded or run.errors or run.mega_blocked)
    ):
        try:
            await run.client.send_message(NOTIFY_CHAT, report[:3500], parse_mode=None)
        except Exception as exc:
            log(f"[warn] notify failed: {exc!r}")


# ======================================================================= main
def parse_args(argv=None):
    def to_int(default):
        return lambda s: int(s) if str(s).strip() else default

    p = argparse.ArgumentParser()
    p.add_argument("--urls", default="")
    p.add_argument("--channel", default="AUTO")
    p.add_argument("--quality", default="1080p,720p")
    p.add_argument("--title", default="")
    p.add_argument("--max-files", type=to_int(10), default=10)
    p.add_argument("--batch", type=to_int(1), default=1)
    p.add_argument("--max-batches", type=to_int(5), default=5)
    p.add_argument("--queue-file", default="queue.json")
    p.add_argument("--dry-run", action="store_true", help="list what would be picked, download nothing")
    return p.parse_args(argv)


async def run_main(argv=None) -> None:
    args = parse_args(argv)
    work_dir = Path(DOWNLOAD_DIR)
    shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    state = load_state(STATE_FILE)
    queue = load_queue(args.queue_file)
    jobs, finished = build_jobs(args.urls, queue or [])
    if not jobs:
        log("No URLs or queue items provided.")
        log("Run complete. Total uploaded: 0 file(s) | Remaining series in queue: 0 | has_more=False")
        Path("queue_status.json").write_text(json.dumps({"has_more": False}), encoding="utf-8")
        return

    client = None if args.dry_run else await create_client()
    run = Run(
        args=args, state=state, client=client, work_dir=work_dir,
        q=asyncio.Queue(maxsize=PREFETCH), deadline=time.time() + MAX_RUNTIME_MIN * 60,
        finished=finished, done_eps=set(state["episodes"]), done_files=set(state["uploaded"]),
        seen_keys=set(state["episodes"]),
    )
    log(
        f"[run] {len(jobs)} job(s) | quality: {' > '.join(parse_prefs(args.quality))} | "
        f"max_files={args.max_files} | mega login={'yes' if mega_auth() else 'no'}"
        f"{' | DRY RUN' if args.dry_run else ''}"
    )
    try:
        prod = asyncio.create_task(producer(run, jobs))
        cons = asyncio.create_task(consumer(run))
        await prod
        await cons
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    remaining = 0
    if queue is not None and not args.dry_run:
        left = remaining_queue(queue, run.finished)
        remaining = len(left)
        Path(args.queue_file).write_text(json.dumps(left, indent=2, ensure_ascii=False), encoding="utf-8")
    has_more = bool(
        (remaining > 0 or run.unfinished_cli)
        and run.stop in ("cap", "time")
        and not run.mega_blocked
        and not args.dry_run
    )
    await finish(run, remaining, has_more)
    if client is not None:
        await client.disconnect()
    log(
        f"Run complete. Total uploaded: {run.uploaded} file(s) | "
        f"Remaining series in queue: {remaining} | has_more={has_more}"
    )


if __name__ == "__main__":
    asyncio.run(run_main())
