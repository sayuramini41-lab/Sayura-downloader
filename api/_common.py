from urllib.parse import urlparse

from yt_dlp import YoutubeDL

ALLOWED_HOSTS = ("tiktok.com",)


def is_tiktok(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


def extract(url: str):
    """Return (ydl, info). Caller should use ydl.cookiejar for the CDN request."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": "best",
        "socket_timeout": 15,
    }
    ydl = YoutubeDL(opts)
    info = ydl.extract_info(url, download=False)
    return ydl, info
