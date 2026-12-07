import urllib.request
from urllib.parse import urlparse

from flask import Flask, Response, jsonify, request
from yt_dlp import YoutubeDL

app = Flask(__name__)


def is_tiktok(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def extract(url: str):
    ydl = YoutubeDL({
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": "best",
        "socket_timeout": 15,
    })
    info = ydl.extract_info(url, download=False)
    return ydl, info


@app.get("/api/info")
def info():
    url = request.args.get("url", "").strip()
    if not is_tiktok(url):
        return jsonify(error="Please give a valid TikTok link"), 400
    try:
        _, data = extract(url)
        return jsonify(
            title=data.get("title") or data.get("description") or "Video",
            uploader=data.get("uploader"),
            thumbnail=data.get("thumbnail"),
            duration=data.get("duration"),
        )
    except Exception as e:
        return jsonify(error=str(e)[:300]), 502


@app.get("/api/download")
def download():
    url = request.args.get("url", "").strip()
    if not is_tiktok(url):
        return Response("Please give a valid TikTok link", status=400)
    try:
        ydl, data = extract(url)
        media_url = data["url"]
        headers = dict(data.get("http_headers") or {})
        jar = ydl.cookiejar
        if hasattr(jar, "get_cookie_header"):
            cookie = jar.get_cookie_header(media_url)
            if cookie:
                headers["Cookie"] = cookie

        upstream = urllib.request.urlopen(
            urllib.request.Request(media_url, headers=headers), timeout=25)
        name = f"{data.get('uploader', 'tiktok')}_{data.get('id', 'video')}.mp4"

        def stream():
            try:
                while True:
                    chunk = upstream.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                upstream.close()

        resp = Response(stream(), mimetype="video/mp4")
        resp.headers["Content-Disposition"] = f'attachment; filename="{name}"'
        length = upstream.headers.get("Content-Length")
        if length:
            resp.headers["Content-Length"] = length
        return resp
    except Exception as e:
        return Response("Download failed: " + str(e)[:300], status=502)
