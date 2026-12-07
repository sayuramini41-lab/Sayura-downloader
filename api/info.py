import json
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

from _common import is_tiktok, extract


class handler(BaseHTTPRequestHandler):
    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = parse_qs(urlparse(self.path).query).get("url", [""])[0]
        if not is_tiktok(url):
            return self._send(400, {"error": "Please give a valid TikTok link"})
        try:
            _, info = extract(url)
            self._send(200, {
                "title": info.get("title") or info.get("description") or "Video",
                "uploader": info.get("uploader"),
                "thumbnail": info.get("thumbnail"),
                "duration": info.get("duration"),
            })
        except Exception as e:
            self._send(502, {"error": str(e)[:300]})
