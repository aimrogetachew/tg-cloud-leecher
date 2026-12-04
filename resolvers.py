import re
from urllib.parse import urlparse
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

SESSION = cffi_requests.Session(impersonate="chrome")
TIMEOUT = 25

HOST_PRIORITY = {
    "pixeldrain": 1,
    "gofile": 2,
    "direct": 3,
    "mega": 4,
}


def resolve_pixeldrain(url: str) -> list[dict]:
    """Resolves single Pixeldrain file (/u/ID) or album/list (/l/ID) links."""
    items = []
    m_file = re.search(r"pixeldrain\.com/(?:u|api/file)/([A-Za-z0-9_-]+)", url)
    if m_file:
        fid = m_file.group(1)
        info_r = SESSION.get(f"https://pixeldrain.com/api/file/{fid}/info", timeout=TIMEOUT)
        name, size = f"{fid}.mkv", 0
        if info_r.ok:
            data = info_r.json()
            name = data.get("name") or name
            size = int(data.get("size") or 0)
        items.append({
            "host": "pixeldrain",
            "download_url": f"https://pixeldrain.com/api/file/{fid}?download",
            "filename": name,
            "size": size,
            "headers": {"Referer": "https://pixeldrain.com/"},
        })
        return items

    m_list = re.search(r"pixeldrain\.com/l/([A-Za-z0-9_-]+)", url)
    if m_list:
        lid = m_list.group(1)
        r = SESSION.get(f"https://pixeldrain.com/api/list/{lid}", timeout=TIMEOUT)
        if r.ok:
            for f in (r.json().get("files") or []):
                fid = f.get("id")
                if not fid:
                    continue
                items.append({
                    "host": "pixeldrain",
                    "download_url": f"https://pixeldrain.com/api/file/{fid}?download",
                    "filename": f.get("name") or f"{fid}.mkv",
                    "size": int(f.get("size") or 0),
                    "headers": {"Referer": "https://pixeldrain.com/"},
                })
    return items


def resolve_gofile(url: str) -> list[dict]:
    """Resolves Gofile folder links (/d/ID) using a fresh guest token."""
    m = re.search(r"gofile\.io/d/([A-Za-z0-9_-]+)", url)
    if not m:
        return []
    content_id = m.group(1)
    acc = SESSION.post("https://api.gofile.io/accounts", timeout=TIMEOUT)
    if not acc.ok:
        return []
    token = (acc.json().get("data") or {}).get("token")
    if not token:
        return []

    r = SESSION.get(
        f"https://api.gofile.io/contents/{content_id}?wt=4fd6sg89d7s6",
        headers={"Authorization": f"Bearer {token}"},
        timeout=TIMEOUT,
    )
    if not r.ok:
        return []

    children = ((r.json().get("data") or {}).get("children") or {}).values()
    items = []
    for ch in children:
        if ch.get("type") == "file" and ch.get("link"):
            items.append({
                "host": "gofile",
                "download_url": ch["link"],
                "filename": ch.get("name") or "video.mkv",
                "size": int(ch.get("size") or 0),
                "headers": {"Cookie": f"accountToken={token}"},
            })
    return items


def resolve_mirror_url(url: str) -> list[dict]:
    """Resolves any supported host URL into downloadable entries."""
    u = url.strip()
    low = u.lower()
    if "pixeldrain.com" in low:
        return resolve_pixeldrain(u)
    if "gofile.io" in low:
        return resolve_gofile(u)
    if "mega.nz" in low:
        return [{
            "host": "mega",
            "download_url": u,
            "filename": "",
            "size": 0,
            "headers": {},
        }]

    # Follow direct HTTP redirects to check if it lands on Pixeldrain/Gofile/Mega or direct file
    try:
        head = SESSION.get(u, allow_redirects=True, stream=True, timeout=TIMEOUT)
        final_url = str(head.url)
        ctype = (head.headers.get("content-type") or "").lower()
        clen = int(head.headers.get("content-length") or 0)
        head.close()

        if final_url != u and any(h in final_url.lower() for h in ("pixeldrain.com", "gofile.io", "mega.nz")):
            return resolve_mirror_url(final_url)

        if "text/html" not in ctype or re.search(r"\.(mkv|mp4|zip|rar|7z)(\?|$)", final_url, re.I):
            fname = urlparse(final_url).path.rsplit("/", 1)[-1] or "download.mkv"
            return [{
                "host": "direct",
                "download_url": final_url,
                "filename": fname,
                "size": clen,
                "headers": {},
            }]
    except Exception as exc:
        print(f"[resolver] Direct probe skipped for {u}: {exc}")
    return []


def parse_pahe_post(post_url: str, quality_filters: list[str]) -> dict:
    """Extracts title, year, genres, and direct/resolvable mirror URLs from a Pahe post."""
    r = SESSION.get(post_url, timeout=TIMEOUT)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")

    h1 = soup.find("h1")
    raw_title = h1.get_text(" ", strip=True) if h1 else ""
    ym = re.search(r"\b((?:19|20)\d{2})\b", raw_title)
    year = int(ym.group(1)) if ym else None
    clean_title = re.sub(r"\s*\(?(?:19|20)\d{2}\)?.*$", "", raw_title).strip() or raw_title

    genres = [a.get_text(strip=True) for a in soup.select("a[rel='category tag'], .post-cats a")]
    tags = [a.get_text(strip=True) for a in soup.select("a[rel='tag'], .post-tags a")]

    found_links = []
    seen = set()
    q_terms = [q.strip().lower() for q in quality_filters if q.strip()]

    for a in soup.select("a[href]"):
        href = a.get("href", "").strip()
        if not href.startswith("http") or href in seen:
            continue
        low = href.lower()
        host = None
        if "pixeldrain.com" in low:
            host = "pixeldrain"
        elif "gofile.io" in low:
            host = "gofile"
        elif "mega.nz" in low:
            host = "mega"

        if not host:
            continue

        context_text = (a.parent.get_text(" ", strip=True) if a.parent else "") + " " + a.get_text(" ", strip=True)
        if q_terms and not any(q in context_text.lower() for q in q_terms):
            # Keep if no quality labels appear around link (e.g. direct pack)
            if any(res in context_text.lower() for res in ("480p", "720p", "1080p", "2160p", "4k")):
                continue

        seen.add(href)
        found_links.append({"host": host, "url": href, "label": context_text[:100]})

    found_links.sort(key=lambda x: HOST_PRIORITY.get(x["host"], 9))
    return {
        "title": clean_title,
        "year": year,
        "genres": genres,
        "tags": tags,
        "mirrors": found_links,
    }


def fetch_pahe_latest_posts(limit: int = 5) -> list[str]:
    """Fetches newest post URLs via Pahe's WordPress JSON API."""
    api_url = f"https://pahe.ink/wp-json/wp/v2/posts?per_page={max(1, min(limit, 15))}"
    r = SESSION.get(api_url, timeout=TIMEOUT)
    r.raise_for_status()
    return [p["link"] for p in r.json() if p.get("link")]
