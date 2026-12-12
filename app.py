import html
import hashlib
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import os
import subprocess
import tempfile
from urllib.parse import parse_qs, urlparse, unquote

from flask import Flask, Response, jsonify, redirect, request
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

app = Flask(__name__)

UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36")
YT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
CDN_HEADERS = {"User-Agent": UA, "Referer": "https://www.tiktok.com/"}
SHORT_HOSTS = ("vm.tiktok.com", "vt.tiktok.com")

# Optional outbound proxy (e.g. a residential proxy) for every request this app makes.
# Format: http://user:pass@host:port
PROXY_URL = os.environ.get("PROXY_URL", "").strip()
_OPENER = (urllib.request.build_opener(
    urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL}))
    if PROXY_URL else None)


def _urlopen(req, timeout=20):
    if _OPENER:
        return _OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


class UserError(Exception):
    pass


# ----------------------------------------------------------------- helpers
def is_tiktok(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host == "tiktok.com" or host.endswith(".tiktok.com")


FB_HOSTS = ("facebook.com", "fb.watch", "fb.com")
FB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def is_facebook(url: str) -> bool:
    h = _host(url)
    return any(h == d or h.endswith("." + d) for d in FB_HOSTS)


YT_HOSTS = ("youtube.com", "youtu.be")


def is_youtube(url: str) -> bool:
    h = _host(url)
    return any(h == d or h.endswith("." + d) for d in YT_HOSTS)


def is_supported(url: str) -> bool:
    return is_tiktok(url) or is_facebook(url) or is_youtube(url)


def safe(text, default="tiktok"):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(text or default))[:60] or default


def resolve(url: str) -> str:
    """Follow TikTok short links so we can tell /photo/ from /video/."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host in SHORT_HOSTS or (host.endswith("tiktok.com") and p.path.startswith("/t/")):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with _urlopen(req, timeout=15) as r:
                return r.geturl()
        except Exception:
            return url
    return url


_COOKIE_FILES = {}


def cookie_file(env_name="TIKTOK_COOKIES"):
    """Write a Netscape cookies.txt from an env var to /tmp (once per var).

    TIKTOK_COOKIES for TikTok, FB_COOKIES for Facebook.
    YouTube deliberately never uses cookies.
    """
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return None
    path = _COOKIE_FILES.get(env_name)
    if not path or not os.path.isfile(path):
        fd, path = tempfile.mkstemp(prefix="cookies_", suffix=".txt", dir="/tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(raw + "\n")
        _COOKIE_FILES[env_name] = path
    return path


def make_ydl(env_name="TIKTOK_COOKIES", extra=None, is_yt=False):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "http_headers": {"User-Agent": YT_UA if is_yt else UA},
    }
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        opts["impersonate"] = ImpersonateTarget.from_str("chrome")
    except Exception:
        pass

    if is_yt:
        # Cookies are never used for YouTube; configure JS runtime (yt-dlp-ejs) and player clients.
        opts["js_runtimes"] = {"node": {}, "deno": {}}
        opts["extractor_args"] = {
            "youtube": {
                "player_client": ["android_vr", "tv", "web"],
            }
        }
    else:
        cf = cookie_file(env_name) if env_name else None
        if cf:
            opts["cookiefile"] = cf

    if PROXY_URL:
        opts["proxy"] = PROXY_URL
    if extra:
        opts.update(extra)
    return YoutubeDL(opts)


# ------------------------------------------------------------- extraction
def _walk_dicts(value):
    """Yield nested dictionaries from TikTok's page JSON."""
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _photo_item_from_page(page: str, post_id: str):
    """Find the public photo-post item embedded in TikTok's page JSON."""
    page = html.unescape(page)
    candidates = []

    patterns = (
        r'<script[^>]+id=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
        r'<script[^>]+id=["\']SIGI_STATE["\'][^>]*>(.*?)</script>',
        r'<script[^>]+id=["\']RENDER_DATA["\'][^>]*>(.*?)</script>',
    )
    for pattern in patterns:
        for raw in re.findall(pattern, page, flags=re.I | re.S):
            raw = unquote(raw.strip())
            try:
                candidates.append(json.loads(raw))
            except Exception:
                pass

    if not candidates:
        for raw in re.findall(r'<script[^>]*>(.*?)</script>', page, flags=re.I | re.S):
            raw = raw.strip()
            if raw.startswith("{") and ("imagePost" in raw or "itemStruct" in raw):
                try:
                    candidates.append(json.loads(raw))
                except Exception:
                    pass

    for root in candidates:
        for item in _walk_dicts(root):
            if str(item.get("id") or item.get("aweme_id") or "") != str(post_id):
                continue
            image_post = item.get("imagePost") or item.get("image_post")
            if isinstance(image_post, dict) and isinstance(image_post.get("images"), list):
                return item

    found = []
    for root in candidates:
        for item in _walk_dicts(root):
            image_post = item.get("imagePost") or item.get("image_post")
            if isinstance(image_post, dict) and isinstance(image_post.get("images"), list):
                found.append(item)
    return found[0] if len(found) == 1 else None


def extract_photo(url: str, post_id: str):
    """Extract public carousel images from TikTok's server-rendered page data."""
    page_url = re.sub(r"/photo/\d+", f"/video/{post_id}", urlparse(url).path)
    page_url = "https://www.tiktok.com" + page_url
    req = urllib.request.Request(page_url, headers={
        "User-Agent": UA,
        "Referer": "https://www.tiktok.com/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    try:
        with _urlopen(req, timeout=20) as response:
            page = response.read(8 * 1024 * 1024).decode("utf-8", errors="replace")
    except Exception as exc:
        raise UserError(f"Could not read TikTok photo page: {str(exc)[:160]}")

    data = _photo_item_from_page(page, post_id)
    if not data:
        raise UserError(
            "TikTok did not expose photo data for this post. It may be private, "
            "region-restricted, unavailable, or TikTok may have changed its page format."
        )

    image_post = data.get("imagePost") or data.get("image_post") or {}
    images = []
    for im in image_post.get("images") or []:
        urls = ((im.get("imageURL") or {}).get("urlList")) or []
        if not urls:
            urls = im.get("displayImage") or []
        if isinstance(urls, str):
            urls = [urls]
        pick = next((u for u in urls if isinstance(u, str) and ("jpeg" in u or ".jpg" in u)), None)
        pick = pick or next((u for u in urls if isinstance(u, str) and u.startswith("https://")), None)
        if pick:
            images.append(pick)

    if not images:
        raise UserError("TikTok page was found, but it contained no downloadable photo URLs")

    music = data.get("music") or {}
    author = data.get("author") or {}

    video_url = None
    video_headers = CDN_HEADERS
    try:
        video_info = make_ydl().extract_info(
            f"https://www.tiktok.com/@{safe(author.get('uniqueId'), 'user')}/video/{post_id}",
            download=False,
        )
        formats = video_info.get("formats") or []
        playable = [
            f for f in formats
            if isinstance(f.get("url"), str)
            and f["url"].startswith("https://")
            and f.get("vcodec") not in (None, "none")
            and f.get("acodec") not in (None, "none")
        ]

        def video_score(f):
            ext = (f.get("ext") or "").lower()
            vcodec = (f.get("vcodec") or "").lower()
            return (
                ext == "mp4",
                vcodec.startswith(("h264", "avc")),
                f.get("height") or 0,
                f.get("tbr") or 0,
            )

        if playable:
            chosen = max(playable, key=video_score)
            video_url = chosen["url"]
            video_headers = dict(video_info.get("http_headers") or {})
            video_headers.update(chosen.get("http_headers") or {})
            if not video_headers:
                video_headers = CDN_HEADERS
    except Exception:
        pass

    return {
        "type": "photos",
        "id": post_id,
        "ydl": make_ydl(),
        "title": data.get("desc") or "Photo post",
        "description": data.get("desc") or "",
        "uploader": author.get("uniqueId") or author.get("nickname") or "tiktok",
        "images": images,
        "audio_url": music.get("playUrl") or None,
        "audio_title": music.get("title") or "song",
        "video_url": video_url,
        "video_headers": video_headers,
    }


def _fb_cookie_header():
    """Turn the FB_COOKIES Netscape file into a Cookie header (facebook.com only)."""
    pairs = []
    for line in os.environ.get("FB_COOKIES", "").splitlines():
        parts = line.split("\t")
        if line and not line.startswith("#") and len(parts) >= 7 and "facebook.com" in parts[0]:
            pairs.append(f"{parts[5]}={parts[6]}")
    return "; ".join(pairs)


def fb_photo_post(url: str):
    """Read a public Facebook photo page (yt-dlp has no Facebook photo extractor)."""
    mobile_ua = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                 "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36")
    hosts = [url]
    if "://www.facebook.com" in url:
        hosts.append(url.replace("://www.facebook.com", "://m.facebook.com", 1))
    cookie = _fb_cookie_header()

    last_error = "unknown error"
    for target in hosts:
        for ua in (FB_UA, mobile_ua):
            headers = {
                "User-Agent": ua,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none",
                "Upgrade-Insecure-Requests": "1",
            }
            if cookie:
                headers["Cookie"] = cookie
            try:
                with _urlopen(urllib.request.Request(target, headers=headers), timeout=20) as r:
                    page = html.unescape(r.read(6 * 1024 * 1024).decode("utf-8", errors="replace"))
            except Exception as exc:
                last_error = str(exc)[:160]
                continue
            images, meta_title, meta_desc = _fb_images(page)
            if images:
                return _fb_post(url, images, meta_title, meta_desc)
            last_error = "page had no photo"
    raise UserError(
        f"Could not read the Facebook photo ({last_error}). It may be private, "
        "or Facebook is blocking the server. Adding FB_COOKIES may help (see README)."
    )


def _fb_full_text(page: str) -> str:
    """Longest "message": {"text": ...} string embedded in the post page's JSON."""
    best = ""
    for raw in re.findall(r'"message"\s*:\s*\{\s*"text"\s*:\s*"((?:[^"\\]|\\.)*)"', page):
        try:
            text = json.loads('"' + raw + '"')
        except Exception:
            continue
        if len(text) > len(best):
            best = text
    return best.strip()


def _fb_images(page: str):
    """Return (images, title, description) from a Facebook post page."""
    def meta(prop):
        m = re.search(r'<meta[^>]+property=["\']' + re.escape(prop) + r'["\'][^>]*content=["\']([^"\']+)["\']', page)
        return html.unescape(m.group(1)) if m else None

    title, desc = meta("og:title"), meta("og:description")
    full = _fb_full_text(page)
    if full and len(full) > len(desc or ""):
        desc = full
    og = meta("og:image")
    if og:
        return [og], title, desc
    seen, images = set(), []
    for raw in re.findall(r'https:(?:\\/|/){2}scontent[^"\s<>]+', page):
        u = raw.replace("\\/", "/")
        if not re.search(r"\.(jpg|jpeg|png|webp)\b", u):
            continue
        key = u.split("?")[0]
        if key not in seen:
            seen.add(key)
            images.append(u)
        if len(images) >= 4:
            break
    return images, title, desc


def _fb_post(url, images, title, description=None):
    m = re.search(r"(\d{6,})", url)
    return {
        "type": "photos",
        "id": m.group(1) if m else "fb",
        "ydl": None,
        "title": title or "Facebook photo",
        "description": description or "",
        "uploader": "facebook",
        "images": images,
        "audio_url": None,
        "audio_title": "song",
        "video_url": None,
        "video_headers": CDN_HEADERS,
        "image_headers": {"User-Agent": FB_UA, "Referer": "https://www.facebook.com/"},
    }


def _pick_stream_url(info, fid=None):
    formats = [
        f for f in (info.get("formats") or [])
        if isinstance(f.get("url"), str) and f["url"].startswith("https://")
    ]
    if fid:
        exact = next((x for x in formats if str(x.get("format_id")) == str(fid)), None)
        if exact:
            return exact

    progressive = [
        f for f in formats
        if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none")
    ]
    if progressive:
        progressive.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
        return progressive[0]

    videos = [f for f in formats if f.get("vcodec") not in (None, "none")]
    if videos:
        videos.sort(key=lambda f: (f.get("height") or 0, f.get("tbr") or 0), reverse=True)
        return videos[0]

    if info.get("url"):
        return {"url": info["url"], "http_headers": info.get("http_headers")}

    raise UserError("No downloadable stream URL found for this video")



# -------------------------------------------------- YouTube public instances
PIPED_INSTANCES = [
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.leptons.xyz",
    "https://piped-api.privacy.com.de",
    "https://pipedapi.adminforge.de",
    "https://api.piped.yt",
    "https://pipedapi.drgns.space",
    "https://pipedapi.owo.si",
    "https://pipedapi.ducks.party",
    "https://piped-api.codespace.cz",
    "https://pipedapi.reallyaweso.me",
    "https://api.piped.private.coffee",
    "https://pipedapi.darkness.services",
]

INVIDIOUS_INSTANCES = [
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://yt.chocolatemoo53.com",
    "https://invidious.tiekoetter.com",
    "https://yewtu.be",
    "https://invidious.privacydev.net",
]


def _yt_video_id(url: str) -> str:
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host == "youtu.be" or host.endswith(".youtu.be"):
        vid = p.path.strip("/").split("/")[0]
        if vid:
            return vid
    qs = parse_qs(p.query)
    if qs.get("v"):
        return qs["v"][0]
    m = re.search(r"/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})", p.path)
    if m:
        return m.group(1)
    raise UserError("Could not find a valid YouTube video ID in that link")


def _fetch_json(api_url: str, timeout: int = 8):
    req = urllib.request.Request(
        api_url,
        headers={
            "User-Agent": YT_UA,
            "Accept": "application/json",
        },
    )
    with _urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace"))



# ------------------------------------------------------------- SaveNow fallback
# Python port of the SaveNow flow used by the tested Node.js source.
SAVENOW_BASE = "https://p.savenow.to"
SAVENOW_KEY = "dfcb6d76f2f6a9894gjkege8a4ab232222"
SAVENOW_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json",
    "Referer": "https://y2down.cc/",
    "Origin": "https://y2down.cc",
}


def _savenow_json(url: str, headers=None, payload=None, timeout=20):
    request_headers = dict(SAVENOW_HEADERS)
    if headers:
        request_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=request_headers)
    with _urlopen(req, timeout=timeout) as response:
        return json.loads(response.read(2 * 1024 * 1024).decode("utf-8", errors="replace"))


def _savenow_download(video_id: str, media_format: str):
    """Resolve a SaveNow MP4/MP3 link; no npm package or Node dependency required."""
    challenge = _savenow_json(f"{SAVENOW_BASE}/api/pow/challenge", timeout=15)
    if not isinstance(challenge, dict) or not challenge.get("salt"):
        raise UserError("SaveNow challenge failed")

    difficulty = int(challenge.get("difficulty") or 0)
    if difficulty < 0 or difficulty > 8:
        raise UserError("SaveNow challenge difficulty is outside the supported limit")

    prefix = "0" * difficulty
    nonce = 0
    while nonce < 100_000_000:
        digest = hashlib.sha256(f"{challenge['salt']}:{nonce}".encode()).hexdigest()
        if digest.startswith(prefix):
            break
        nonce += 1
    else:
        raise UserError("SaveNow proof-of-work could not be completed")

    verified = _savenow_json(
        f"{SAVENOW_BASE}/api/pow/verify",
        headers={"Authorization": ""},
        payload={
            "salt": challenge["salt"],
            "difficulty": challenge.get("difficulty"),
            "expires_at": challenge.get("expires_at"),
            "signature": challenge.get("signature"),
            "nonce": nonce,
        },
        timeout=15,
    )
    if not isinstance(verified, dict) or not verified.get("success") or not verified.get("token"):
        raise UserError("SaveNow token verification failed")

    auth_headers = {"Authorization": "Bearer " + verified["token"]}
    query = (
        "format=" + urllib.parse.quote(str(media_format), safe="") +
        "&url=" + urllib.parse.quote(
            "https://www.youtube.com/watch?v=" + video_id, safe=""
        ) +
        "&apikey=" + urllib.parse.quote(SAVENOW_KEY, safe="")
    )
    started = _savenow_json(
        f"{SAVENOW_BASE}/api/v2/download?{query}",
        headers=auth_headers,
        timeout=30,
    )
    if not isinstance(started, dict) or not started.get("success") or not started.get("progress_url"):
        raise UserError((started or {}).get("message") or "SaveNow refused the request")

    progress_url = started["progress_url"]
    if not isinstance(progress_url, str) or not progress_url.startswith("https://"):
        raise UserError("SaveNow returned an invalid progress URL")

    for _ in range(120):
        progress = _savenow_json(progress_url, headers=auth_headers, timeout=15)
        if isinstance(progress, dict):
            final_url = (
                progress.get("download_url") or progress.get("url") or
                progress.get("downloadUrl") or progress.get("file_url") or
                progress.get("file") or progress.get("link")
            )
            if isinstance(final_url, str) and final_url.startswith("https://"):
                return {
                    "url": final_url,
                    "title": started.get("title") or progress.get("title") or video_id,
                }
            text_value = str(progress.get("text") or "").lower()
            if text_value == "error" or progress.get("success") == 1:
                raise UserError(progress.get("message") or progress.get("text") or "SaveNow conversion failed")
        time.sleep(0.7)

    raise UserError("SaveNow conversion timed out")


def _try_savenow(video_id: str):
    """Provide one combined 360p MP4 format when public instances are unavailable."""
    result = _savenow_download(video_id, "360")
    return {
        "id": video_id,
        "title": result.get("title") or "YouTube Video",
        "uploader": "YouTube",
        "thumbnail": None,
        "duration": None,
        "formats": [{
            "format_id": "savenow_360",
            "url": result["url"],
            "ext": "mp4",
            "height": 360,
            "vcodec": "h264",
            "acodec": "mp4a",
            "tbr": 0,
            "filesize": None,
            "http_headers": {"User-Agent": YT_UA},
        }],
        "http_headers": {"User-Agent": YT_UA},
    }


def _parse_quality_height(label: str) -> int:
    m = re.search(r"(\d{3,4})p", str(label or ""))
    return int(m.group(1)) if m else 0


def _try_piped(video_id: str):
    custom = [x.strip().rstrip("/") for x in os.environ.get("PIPED_INSTANCES", "").split(",") if x.strip()]
    instances = custom + [x for x in PIPED_INSTANCES if x not in custom]

    for base in instances:
        try:
            data = _fetch_json(f"{base}/streams/{video_id}", timeout=7)
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("error"):
            continue

        formats = []
        # Combined audio+video streams (videoOnly == False)
        for idx, s in enumerate(data.get("videoStreams") or []):
            stream_url = s.get("url")
            if not stream_url or not stream_url.startswith("https://"):
                continue
            if s.get("videoOnly") is True:
                continue
            quality = s.get("quality") or ""
            height = _parse_quality_height(quality)
            fmt = (s.get("format") or "MP4").lower()
            codec = (s.get("codec") or "").lower()
            formats.append({
                "format_id": f"piped_v_{idx}",
                "url": stream_url,
                "ext": "webm" if "webm" in fmt else "mp4",
                "height": height,
                "vcodec": codec or "avc1",
                "acodec": "mp4a",
                "tbr": (s.get("bitrate") or 0) / 1000.0,
                "filesize": s.get("contentLength"),
                "http_headers": {"User-Agent": YT_UA},
            })

        # Audio-only streams
        audio_streams = data.get("audioStreams") or []
        audio_streams_sorted = sorted(
            [a for a in audio_streams if isinstance(a.get("url"), str) and a["url"].startswith("https://")],
            key=lambda a: a.get("bitrate") or 0,
            reverse=True,
        )
        for idx, a in enumerate(audio_streams_sorted):
            fmt = (a.get("format") or "M4A").lower()
            formats.append({
                "format_id": f"piped_a_{idx}",
                "url": a["url"],
                "ext": "webm" if "webm" in fmt or "opus" in fmt else "m4a",
                "height": 0,
                "vcodec": "none",
                "acodec": a.get("codec") or "mp4a",
                "tbr": (a.get("bitrate") or 0) / 1000.0,
                "filesize": a.get("contentLength"),
                "http_headers": {"User-Agent": YT_UA},
            })

        if not formats:
            continue

        return {
            "id": video_id,
            "title": data.get("title") or "YouTube Video",
            "uploader": data.get("uploader") or "YouTube",
            "thumbnail": data.get("thumbnailUrl"),
            "duration": data.get("duration"),
            "formats": formats,
            "http_headers": {"User-Agent": YT_UA},
        }
    return None


def _try_invidious(video_id: str):
    custom = [x.strip().rstrip("/") for x in os.environ.get("INVIDIOUS_INSTANCES", "").split(",") if x.strip()]
    instances = custom + [x for x in INVIDIOUS_INSTANCES if x not in custom]

    for base in instances:
        try:
            data = _fetch_json(f"{base}/api/v1/videos/{video_id}", timeout=7)
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("error"):
            continue

        formats = []
        # formatStreams in Invidious are progressive (combined audio + video)
        for idx, s in enumerate(data.get("formatStreams") or []):
            stream_url = s.get("url")
            if not stream_url or not stream_url.startswith("https://"):
                continue
            quality = s.get("qualityLabel") or s.get("resolution") or ""
            height = _parse_quality_height(quality)
            container = (s.get("container") or "mp4").lower()
            formats.append({
                "format_id": f"inv_v_{idx}",
                "url": stream_url,
                "ext": container,
                "height": height,
                "vcodec": s.get("encoding") or "avc1",
                "acodec": "mp4a",
                "tbr": 0,
                "filesize": None,
                "http_headers": {"User-Agent": YT_UA},
            })

        # adaptiveFormats for audio-only
        adaptive = data.get("adaptiveFormats") or []
        audio_only = [
            a for a in adaptive
            if isinstance(a.get("url"), str)
            and a["url"].startswith("https://")
            and str(a.get("type") or "").startswith("audio/")
        ]
        audio_only.sort(key=lambda a: int(a.get("bitrate") or 0), reverse=True)
        for idx, a in enumerate(audio_only):
            atype = str(a.get("type") or "").lower()
            formats.append({
                "format_id": f"inv_a_{idx}",
                "url": a["url"],
                "ext": "webm" if "webm" in atype or "opus" in atype else "m4a",
                "height": 0,
                "vcodec": "none",
                "acodec": "opus" if "opus" in atype else "mp4a",
                "tbr": int(a.get("bitrate") or 0) / 1000.0,
                "filesize": int(a["clen"]) if str(a.get("clen") or "").isdigit() else None,
                "http_headers": {"User-Agent": YT_UA},
            })

        if not formats:
            continue

        thumbs = data.get("videoThumbnails") or []
        thumb = thumbs[0].get("url") if thumbs else None
        return {
            "id": video_id,
            "title": data.get("title") or "YouTube Video",
            "uploader": data.get("author") or "YouTube",
            "thumbnail": thumb,
            "duration": data.get("lengthSeconds"),
            "formats": formats,
            "http_headers": {"User-Agent": YT_UA},
        }
    return None


# ------------------------------------------------ YouTube via the yt-download API
# Your own Vercel project (Yt-download). Override with the YT_API_BASE env var.
YT_API_BASE = os.environ.get("YT_API_BASE", "https://ytdownload-chi.vercel.app").strip().rstrip("/")
YT_QUALITIES = [144, 240, 360, 480, 720, 1080, 1440]  # qualities the API accepts


def _yt_api(path: str, params: dict, timeout: int = 58):
    req = urllib.request.Request(
        f"{YT_API_BASE}/api/{path}?" + urllib.parse.urlencode(params),
        headers={"User-Agent": YT_UA, "Accept": "application/json"},
    )
    try:
        with _urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read(1024 * 1024).decode("utf-8", errors="replace"))
        except Exception:
            raise UserError(f"YouTube service returned HTTP {e.code}")
    except Exception as e:
        raise UserError("YouTube service is not reachable: " + str(e)[:120])


def _yt_watch_url(video_id: str) -> str:
    return "https://www.youtube.com/watch?v=" + video_id


def _nearest_quality(h: int) -> int:
    return min(YT_QUALITIES, key=lambda q: abs(q - h))


def extract_youtube_public(url: str):
    video_id = _yt_video_id(url)
    data = _yt_api("ytlist", {"url": _yt_watch_url(video_id)})
    if not isinstance(data, dict) or not data.get("status"):
        raise UserError((data or {}).get("message") or "YouTube service could not read this video")

    heights = set()
    for f in data.get("formats") or []:
        if not f.get("audio") and f.get("resolution"):
            heights.add(_nearest_quality(int(f["resolution"])))
    if not heights:
        heights = {360, 720}

    formats = []
    for h in sorted(heights):
        formats.append({
            "format_id": f"ytapi_{h}",
            # the yt-download API merges video + audio and streams one MP4 with sound
            "url": f"{YT_API_BASE}/api/ytmux?" + urllib.parse.urlencode({"url": _yt_watch_url(video_id), "quality": h}),
            "ext": "mp4", "height": h, "vcodec": "h264", "acodec": "mp4a",
            "tbr": 0, "filesize": None, "http_headers": {"User-Agent": YT_UA},
        })
    formats.append({  # marker so the UI shows the "song" button; resolved in /api/download
        "format_id": "ytapi_audio", "url": f"{YT_API_BASE}/api/ytmp3", "ext": "m4a",
        "height": 0, "vcodec": "none", "acodec": "mp4a", "tbr": 0, "filesize": None,
        "http_headers": {"User-Agent": YT_UA},
    })
    info = {
        "id": video_id,
        "title": data.get("title") or "YouTube Video",
        "uploader": "YouTube",
        "thumbnail": data.get("thumbnail"),
        "duration": data.get("duration"),
        "formats": formats,
        "http_headers": {"User-Agent": YT_UA},
    }
    return {
        "type": "video", "id": video_id, "ydl": None, "info": info,
        "title": info["title"], "uploader": info["uploader"],
    }


def extract_video(url: str):
    if is_youtube(url):
        return extract_youtube_public(url)
    fb = is_facebook(url)
    yt = False
    if yt:
        name, env_name = "YouTube", None
    elif fb:
        name, env_name = "Facebook", "FB_COOKIES"
    else:
        name, env_name = "TikTok", "TIKTOK_COOKIES"

    ydl = make_ydl(env_name, is_yt=yt)
    try:
        info = ydl.extract_info(url, download=False)
    except DownloadError as exc:
        msg = str(exc)
        low = msg.lower()
        if fb and "no video" in low:
            return fb_photo_post(url)
        if any(k in low for k in ("log in", "login", "sign in", "comfortable", "not a bot")):
            if yt:
                raise UserError(
                    "YouTube blocked this request without sign-in on this IP. "
                    "Try another public video or check network/IP restrictions."
                )
            raise UserError(
                f"{name} needs a logged-in session for this post. Add your {name} "
                f"cookies as the {env_name} env var in Vercel and redeploy (see README). "
                f"[yt-dlp said: {msg.splitlines()[0][:220]}]"
            )
        if "blocked" in low:
            raise UserError(f"{name} blocked this server's IP for this post. Try again later.")
        raise UserError(msg.split("\n")[0][:250])

    return {
        "type": "video",
        "id": info.get("id"),
        "ydl": ydl,
        "info": info,
        "title": info.get("title") or info.get("description") or "Video",
        "uploader": info.get("uploader") or ("youtube" if yt else "tiktok"),
    }


_CACHE = {}


def get_post(url: str):
    now = time.time()
    hit = _CACHE.get(url)
    if hit and now - hit[0] < 300:
        return hit[1]

    final = resolve(url)
    m = re.search(r"/photo/(\d+)", urlparse(final).path) if is_tiktok(final) else None
    post = extract_photo(final.split("?")[0], m.group(1)) if m else extract_video(final)

    if len(_CACHE) > 32:
        _CACHE.clear()
    _CACHE[url] = (now, post)
    return post


def video_options(info, require_audio=False):
    """Collapse yt-dlp's format list into (watermark, height) choices."""
    best = {}
    for f in info.get("formats") or []:
        if not f.get("url") or f.get("vcodec") in (None, "none"):
            continue
        if require_audio and f.get("acodec") in (None, "none"):
            continue
        note = (f.get("format_note") or "").lower()
        if "unplayable" in note:
            continue
        wm = "watermark" in note or f.get("format_id") in ("download", "download_addr")
        height = f.get("height")
        codec = (f.get("vcodec") or "").lower()
        h264 = codec.startswith(("h264", "avc"))
        key = (wm, height)
        score = (h264, f.get("tbr") or 0)
        if key not in best or score > best[key][0]:
            best[key] = (score, f)

    out = []
    for (wm, height), (_, f) in best.items():
        label = f"{height}p" if height else (f.get("format_id") or "video")
        size = f.get("filesize") or f.get("filesize_approx")
        out.append({
            "id": f["format_id"],
            "label": label,
            "height": height or 0,
            "watermark": wm,
            "size": size,
        })
    out.sort(key=lambda o: (o["watermark"], -o["height"]))
    return out


def audio_format(info):
    for f in info.get("formats") or []:
        if f.get("url") and f.get("vcodec") == "none" and f.get("acodec") not in (None, "none"):
            return f
    return None


# ---------------------------------------------------------------- streaming
def stream_response(media_url, headers, filename, mimetype):
    upstream = _urlopen(
        urllib.request.Request(media_url, headers=headers), timeout=25)

    def gen():
        try:
            while True:
                chunk = upstream.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            upstream.close()

    resp = Response(gen(), mimetype=mimetype)
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    length = upstream.headers.get("Content-Length")
    if length:
        resp.headers["Content-Length"] = length
    return resp


def format_headers(post, f):
    headers = dict(post["info"].get("http_headers") or {})
    headers.update(f.get("http_headers") or {})
    ydl = post.get("ydl")
    if ydl is not None:
        jar = getattr(ydl, "cookiejar", None)
        if hasattr(jar, "get_cookie_header"):
            cookie = jar.get_cookie_header(f["url"])
            if cookie:
                headers["Cookie"] = cookie
    return headers


def audio_ext(url):
    mime = (parse_qs(urlparse(url).query).get("mime_type") or [""])[0]
    return "mp3" if "mpeg" in mime else "m4a"


def image_ext(url):
    return "jpg" if ("jpeg" in url or ".jpg" in url) else "webp"


def fetch_to_file(media_url, headers, target, max_bytes):
    """Download one extracted TikTok CDN asset to a temporary file."""
    req = urllib.request.Request(media_url, headers=headers)
    total = 0
    with _urlopen(req, timeout=20) as upstream, open(target, "wb") as out:
        while True:
            chunk = upstream.read(64 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise UserError("Media asset is too large to convert on this server")
            out.write(chunk)
    if total == 0:
        raise UserError("TikTok returned an empty media file")
    return total


def generated_photo_video_response(post, filename):
    """Build a one-photo TikTok post as MP4 using its original photo and song."""
    if not post.get("images"):
        raise UserError("No photo is available for video creation")
    if not post.get("audio_url"):
        raise UserError("This photo post has no accessible song, so an MP4 cannot be created")
    if len(post["images"]) != 1:
        raise UserError("Video creation is currently supported for single-photo posts")

    try:
        import imageio_ffmpeg
    except ImportError:
        raise UserError("Video converter is not installed. Redeploy after updating requirements.txt")

    temp_dir = tempfile.mkdtemp(prefix="sayura_", dir="/tmp")
    image_path = os.path.join(temp_dir, "photo_input")
    audio_path = os.path.join(temp_dir, "song_input")
    output_path = os.path.join(temp_dir, "sayura_output.mp4")

    try:
        fetch_to_file(post["images"][0], CDN_HEADERS, image_path, 20 * 1024 * 1024)
        fetch_to_file(post["audio_url"], CDN_HEADERS, audio_path, 35 * 1024 * 1024)

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        command = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-framerate", "24", "-i", image_path,
            "-i", audio_path,
            "-map", "0:v:0", "-map", "1:a:0",
            "-vf", "scale='min(1080,iw)':-2,format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "27",
            "-tune", "stillimage", "-c:a", "aac", "-b:a", "128k",
            "-shortest", "-t", "60", "-movflags", "+faststart",
            output_path,
        ]
        run = subprocess.run(command, capture_output=True, text=True, timeout=55)
        if run.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) == 0:
            detail = (run.stderr or "FFmpeg could not create the MP4")[-500:]
            raise UserError("Could not create slideshow video: " + detail)
    except subprocess.TimeoutExpired:
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise UserError("Video conversion took too long on the server. Try a shorter song")
    except UserError:
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except Exception as exc:
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise UserError("Video creation failed: " + str(exc)[:180])

    file_size = os.path.getsize(output_path)

    def generate():
        try:
            with open(output_path, "rb") as media:
                while True:
                    chunk = media.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            try:
                import shutil
                shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception:
                pass

    response = Response(generate(), mimetype="video/mp4")
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["Content-Length"] = str(file_size)
    response.headers["Cache-Control"] = "no-store"
    return response


# ------------------------------------------------------------------- routes
def get_url_arg():
    url = request.args.get("url", "").strip()
    if not is_supported(url):
        raise UserError("Please give a valid TikTok, Facebook or YouTube link")
    return url


@app.errorhandler(UserError)
def handle_user_error(e):
    return jsonify(error=str(e)), 400


@app.errorhandler(Exception)
def handle_error(e):
    return jsonify(error=str(e)[:300]), 502


@app.get("/api/info")
def info():
    url = get_url_arg()
    post = get_post(url)
    if post["type"] == "photos":
        return jsonify(
            type="photos",
            title=post["title"],
            uploader=post["uploader"],
            images=post["images"],
            has_audio=bool(post["audio_url"]),
            description=post.get("description") or "",
            audio_title=post["audio_title"],
            has_video=bool(post.get("video_url") or (len(post.get("images") or []) == 1 and post.get("audio_url"))),
            video_mode="native" if post.get("video_url") else ("photo_audio" if len(post.get("images") or []) == 1 and post.get("audio_url") else "unavailable"),
        )
    data = post["info"]
    return jsonify(
        type="video",
        title=post["title"],
        uploader=post["uploader"],
        thumbnail=data.get("thumbnail"),
        duration=data.get("duration"),
        formats=video_options(data, require_audio=is_youtube(url)),
        has_audio=audio_format(data) is not None,
    )


@app.get("/api/download")
def download():
    url = get_url_arg()
    kind = request.args.get("kind", "video")
    post = get_post(url)
    base = f"{safe(post['uploader'])}_{safe(post['id'], 'post')}"

    # ---- song
    if kind == "audio":
        if post["type"] == "photos":
            if not post["audio_url"]:
                raise UserError("No song found for this post")
            media, headers = post["audio_url"], CDN_HEADERS
        else:
            f = audio_format(post["info"])
            if is_youtube(url):
                r = _yt_api("ytmp3", {"url": _yt_watch_url(post["id"]), "format": "mp3"})
                if not r.get("status") or not r.get("url"):
                    raise UserError(r.get("message") or "YouTube service could not get the audio")
                if os.environ.get("YT_PROXY_STREAM") != "1":
                    return redirect(r["url"], code=302)  # browser downloads straight from the CDN
                media, headers = r["url"], {"User-Agent": YT_UA}
            elif not f:
                raise UserError("No separate audio track for this video")
            else:
                media, headers = f["url"], format_headers(post, f)
        ext = audio_ext(media)
        return stream_response(media, headers, f"{base}.{ext}",
                               "audio/mpeg" if ext == "mp3" else "audio/mp4")

    # ---- photos
    if post["type"] == "photos":
        images = post["images"]
        img_headers = post.get("image_headers") or CDN_HEADERS
        if kind == "video":
            if post.get("video_url"):
                return stream_response(
                    post["video_url"], post.get("video_headers") or CDN_HEADERS,
                    f"{base}.mp4", "video/mp4"
                )
            return generated_photo_video_response(post, f"{base}.mp4")
        if kind == "text":
            body = (post.get("description") or "").encode("utf-8")
            if not body:
                raise UserError("This post has no caption text")
            resp = Response(body, mimetype="text/plain; charset=utf-8")
            resp.headers["Content-Disposition"] = f'attachment; filename="{base}.txt"'
            return resp
        if kind == "image":
            i = int(request.args.get("i", "0"))
            if not 0 <= i < len(images):
                raise UserError("Photo number out of range")
            ext = image_ext(images[i])
            return stream_response(images[i], img_headers, f"{base}_{i + 1:02d}.{ext}",
                                   "image/jpeg" if ext == "jpg" else "image/webp")
        if kind == "zip":
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
                for i, u in enumerate(images):
                    req = urllib.request.Request(u, headers=img_headers)
                    with _urlopen(req, timeout=25) as r:
                        z.writestr(f"{base}_{i + 1:02d}.{image_ext(u)}", r.read())
            resp = Response(buf.getvalue(), mimetype="application/zip")
            resp.headers["Content-Disposition"] = f'attachment; filename="{base}.zip"'
            return resp
        raise UserError("This is a photo post. Use kind=image, zip or audio")

    # ---- video
    data = post["info"]
    fid = request.args.get("fid")
    f = _pick_stream_url(data, fid)
    if is_youtube(url) and str(f.get("format_id", "")).startswith("ytapi_"):
        return redirect(f["url"], code=302)
    ext = f.get("ext") or "mp4"
    mime = "video/webm" if ext == "webm" else "video/mp4"
    return stream_response(f["url"], format_headers(post, f), f"{base}.{ext}", mime)
