import hashlib
import os
import re


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


TG_API_ID = _env_int("TG_API_ID", 0)
TG_API_HASH = os.environ.get("TG_API_HASH", "").strip()
TG_SESSION = os.environ.get("TG_SESSION", "").strip()

# Free-tier safety guards (Telegram Free = 2 GB max; GitHub runner disk = 14 GB)
MAX_FILE_SIZE_BYTES = int(_env_float("MAX_FILE_SIZE_GB", 1.95) * 1024 * 1024 * 1024)
MAX_ARCHIVE_SIZE_BYTES = int(_env_float("MAX_ARCHIVE_SIZE_GB", 15.0) * 1024 * 1024 * 1024)
MIN_VIDEO_SIZE_BYTES = 15 * 1024 * 1024  # Skip tiny samples/trailers under 15 MB
UPLOAD_DELAY_MIN = _env_int("UPLOAD_DELAY_MIN", 6)
UPLOAD_DELAY_MAX = _env_int("UPLOAD_DELAY_MAX", 12)
DOWNLOAD_DIR = os.environ.get("DOWNLOAD_DIR", "").strip() or "/tmp/tg_leech_work"
STATE_FILE = os.environ.get("STATE_FILE", "").strip() or ".leech_state.json"

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm", ".ts"}
ARCHIVE_EXTS = {".zip", ".rar", ".7z"}

CHANNELS = {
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
    "SCIFI": -1004333920632,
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

SERIES_POOL = ["SERIES", "SERIES_2", "SERIES_3", "SERIES_4"]

GENRE_ROUTING = [
    ("DOCUMENTARY", ["documentary", "docuseries"]),
    ("HORROR", ["horror", "slasher"]),
    ("SCIFI", ["sci-fi", "science fiction", "scifi"]),
    ("FANTASY", ["fantasy"]),
    ("THRILLER", ["thriller"]),
    ("CRIME", ["crime", "gangster"]),
    ("MYSTERY", ["mystery", "detective"]),
    ("WAR_HISTORY", ["war", "history", "historical"]),
    ("ACTION", ["action"]),
    ("ADVENTURE", ["adventure"]),
    ("ROMANCE", ["romance"]),
    ("COMEDY", ["comedy"]),
    ("FAMILY", ["family"]),
]


def is_series_filename(name: str) -> bool:
    return bool(
        re.search(
            r"(?:\bS\d{1,2}\s*E\d{1,4}\b|\b\d{1,2}x\d{1,4}\b|\bSeason\s*\d{1,2}\b|\bEp(?:isode)?\.?\s*\d{1,4}\b)",
            name or "",
            re.IGNORECASE,
        )
    )


def pick_channel(
    title: str,
    filename: str = "",
    genres: list | None = None,
    tags: list | None = None,
    year: int | None = None,
    override_key: str = "AUTO",
) -> tuple[str, int]:
    """Deterministically routes media to one of the 33 configured channels."""
    ov = (override_key or "AUTO").strip().upper()
    if ov and ov != "AUTO":
        if ov in CHANNELS:
            return ov, CHANNELS[ov]
        if re.fullmatch(r"-100\d+", ov):
            return "CUSTOM", int(ov)

    blob = " ".join([
        title or "",
        filename or "",
        " ".join(genres or []),
        " ".join(tags or []),
    ]).lower()

    # 1. Language / special categories first
    if any(k in blob for k in ["በትርጉም", "ትርጉም", "ተርጓሚ", "amharic dub", "amh dub"]):
        return "AMHARIC_DUBBED", CHANNELS["AMHARIC_DUBBED"]
    if re.search(r"[\u1200-\u137F]", title or "") or "amharic" in blob or "ethiopia" in blob:
        return "AMHARIC", CHANNELS["AMHARIC"]
    if "donghua" in blob or ("chinese" in blob and "animation" in blob):
        return "CHINESE_DONGHUA", CHANNELS["CHINESE_DONGHUA"]
    if "anime" in blob or ("japanese" in blob and "animation" in blob):
        return "ANIME", CHANNELS["ANIME"]

    # 2. TV Series -> consistently hash show title across SERIES..SERIES_4
    is_tv = is_series_filename(filename) or is_series_filename(title) or "tv series" in blob or "tv show" in blob
    if is_tv:
        clean_show = re.sub(r"\b(?:s\d{1,2}e\d{1,4}|season\s*\d+|19\d\d|20\d\d)\b.*", "", (title or filename).lower())
        clean_show = re.sub(r"[^a-z0-9]+", "", clean_show) or "default"
        idx = int(hashlib.md5(clean_show.encode()).hexdigest(), 16) % len(SERIES_POOL)
        key = SERIES_POOL[idx]
        return key, CHANNELS[key]

    # 3. Regional movies
    if any(k in blob for k in ["korean", "k-drama", "south korea"]):
        return "KOREAN", CHANNELS["KOREAN"]
    if any(k in blob for k in ["telugu", "tamil", "malayalam", "kannada", "south indian", "tollywood", "kollywood"]):
        return "SOUTH_INDIAN", CHANNELS["SOUTH_INDIAN"]
    if any(k in blob for k in ["hindi", "bollywood"]):
        return "HINDI", CHANNELS["HINDI"]
    if "turkish" in blob:
        return "TURKISH", CHANNELS["TURKISH"]
    if any(k in blob for k in ["french", "spanish", "german", "italian", "swedish", "norwegian", "danish", "european"]):
        return "EUROPEAN", CHANNELS["EUROPEAN"]
    if "animation" in blob or "animated" in blob:
        return "ANIMATION", CHANNELS["ANIMATION"]

    # 4. Classic 90s/80s
    if year and 1980 <= year <= 1999:
        return "CLASSIC_90S", CHANNELS["CLASSIC_90S"]

    # 5. Genre match
    for ch_key, keywords in GENRE_ROUTING:
        if any(kw in blob for kw in keywords):
            return ch_key, CHANNELS[ch_key]

    return "ENGLISH", CHANNELS["ENGLISH"]
