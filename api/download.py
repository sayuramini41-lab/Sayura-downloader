import urllib.request
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

from _common import is_tiktok, extract


class handler(BaseHTTPRequestHandler):
    def _fail(self, code, text):
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = parse_qs(urlparse(self.path).query).get("url", [""])[0]
        if not is_tiktok(url):
            return self._fail(400, "Please give a valid TikTok link")
        try:
            ydl, info = extract(url)
            media_url = info["url"]
            headers = dict(info.get("http_headers") or {})
            cookie = ydl.cookiejar.get_cookie_header(media_url) if hasattr(
                ydl.cookiejar, "get_cookie_header") else ""
            if cookie:
                headers["Cookie"] = cookie

            req = urllib.request.Request(media_url, headers=headers)
            with urllib.request.urlopen(req, timeout=25) as r:
                name = f"{info.get('uploader', 'tiktok')}_{info.get('id', 'video')}.mp4"
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                length = r.headers.get("Content-Length")
                if length:
                    self.send_header("Content-Length", length)
                self.end_headers()
                while True:
                    chunk = r.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except Exception as e:
            self._fail(502, "Download failed: " + str(e)[:300])
