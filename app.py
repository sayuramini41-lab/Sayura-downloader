import html
import io
import json
import re
import time
import urllib.request
import zipfile
import os
import subprocess
import tempfile
from urllib.parse import parse_qs, urlparse, unquote

from flask import Flask, Response, jsonify, request
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

app = Flask(__name__)

UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36")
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
    """Write a Netscape cookies.txt from a Vercel env var to /tmp (once per var).

    TIKTOK_COOKIES for TikTok, FB_COOKIES for Facebook. Nothing is hard-coded.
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


def make_ydl(env_name="TIKTOK_COOKIES", extra=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
    }
    # YouTube deliberately runs without cookies. TikTok/Facebook may still
    # use their own optional cookie environment variables when configured.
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

    # TikTok has used these script containers for its server-rendered state.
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

    # Fallback: inspect JSON-looking script bodies without evaluating JavaScript.
    if not candidates:
        for raw in re.findall(r'<script[^>]*>(.*?)</script>', page, flags=re.I | re.S):
            raw = raw.strip()
            if raw.startswith('{') and ('imagePost' in raw or 'itemStruct' in raw):
                try:
                    candidates.append(json.loads(raw))
                except Exception:
                    pass

    for root in candidates:
        for item in _walk_dicts(root):
            if str(item.get('id') or item.get('aweme_id') or '') != str(post_id):
                continue
            image_post = item.get('imagePost') or item.get('image_post')
            if isinstance(image_post, dict) and isinstance(image_post.get('images'), list):
                return item

    # Some page payloads omit the post id on the nested item; accept only a
    # unique imagePost object from the page to avoid selecting unrelated media.
    found = []
    for root in candidates:
        for item in _walk_dicts(root):
            image_post = item.get('imagePost') or item.get('image_post')
            if isinstance(image_post, dict) and isinstance(image_post.get('images'), list):
                found.append(item)
    return found[0] if len(found) == 1 else None


def extract_photo(url: str, post_id: str):
    """Extract public carousel images from TikTok's server-rendered page data.

    yt-dlp currently treats /photo/ links as unsupported; its private
    _extract_web_data_and_status method is intentionally not used here.
    """
    # TikTok's photo route is not matched by yt-dlp. Its /video/ page for the
    # same post ID can expose the public item JSON, including imagePost.images.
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
            page = response.read(8 * 1024 * 1024).decode('utf-8', errors='replace')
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

    # Do not treat an arbitrary TikTok playAddr or yt-dlp's top-level `url`
    # as a video: some photo posts expose an audio-only rendition there.
    # Select only a format whose metadata confirms BOTH video and audio.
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
        # Prefer broadly compatible MP4/H.264 formats, then higher quality.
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
        # A photo download remains available even if TikTok exposes no
        # combined audio+video rendition for this post.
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
    """Read a public Facebook photo page (yt-dlp has no Facebook photo extractor).

    Tries desktop and mobile hosts/user agents with browser-like headers, since
    Facebook rejects some plain requests with HTTP 400. Uses the post's
    og:image; falls back to a few scontent image URLs in the page JSON.
    """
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
        desc = full  # og:description is cut short; the page JSON has the whole caption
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

def extract_video(url: str):
    fb = is_facebook(url)
    if is_youtube(url):
        name, env_name = "YouTube", None
    elif fb:
        name, env_name = "Facebook", "FB_COOKIES"
    else:
        name, env_name = "TikTok", "TIKTOK_COOKIES"
    ydl_options = None
    if is_youtube(url):
        # Select a single progressive stream (audio + video together). This
        # avoids returning a video-only DASH stream that would have no sound.
        ydl_options = {"format": "best[acodec!=none][vcodec!=none]/best"}
    ydl = make_ydl(env_name, extra=ydl_options)
    try:
        info = ydl.extract_info(url, download=False)
    except DownloadError as exc:
        msg = str(exc)
        low = msg.lower()
        if fb and "no video" in low:
            return fb_photo_post(url)
        if any(k in low for k in ("log in", "login", "sign in", "comfortable", "not a bot")):
            if name == "YouTube":
                raise UserError(
                    "YouTube did not allow this request without signing in. "
                    "This API does not use YouTube cookies; try a public video "
                    "that is available without an account."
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
        "uploader": info.get("uploader") or "tiktok",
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
            continue  # YouTube video-only streams would download without sound
        note = (f.get("format_note") or "").lower()
        if "unplayable" in note:
            continue
        wm = "watermark" in note or f.get("format_id") in ("download", "download_addr")
        height = f.get("height")
        codec = (f.get("vcodec") or "").lower()
        h264 = codec.startswith(("h264", "avc"))
        key = (wm, height)
        score = (h264, f.get("tbr") or 0)  # prefer H.264 (plays everywhere), then bitrate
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
    jar = post["ydl"].cookiejar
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
    """Build a one-photo TikTok post as MP4 using its original photo and song.

    This is a local conversion: image + TikTok CDN audio are combined with
    the ffmpeg binary bundled by imageio-ffmpeg. No third-party downloader API
    is used. The output is streamed from /tmp and removed after the response.
    """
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
            if not f:
                raise UserError("No separate audio track for this video")
            media, headers = f["url"], format_headers(post, f)
        ext = audio_ext(media)
        return stream_response(media, headers, f"{base}.{ext}",
                               "audio/mpeg" if ext == "mp3" else "audio/mp4")

    # ---- photos
    if post["type"] == "photos":
        images = post["images"]
        img_headers = post.get("image_headers") or CDN_HEADERS
        if kind == "video":
            # Prefer a real video rendition if TikTok exposes one. For a
            # single-photo post without a native video stream, create an MP4
            # locally from the original image and the post's own soundtrack.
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
    formats = data.get("formats") or []
    f = next((x for x in formats if x.get("format_id") == fid), None) if fid else None
    if f is None:
        f = {"url": data["url"], "http_headers": data.get("http_headers")}
    return stream_response(f["url"], format_headers(post, f), f"{base}.mp4", "video/mp4")
