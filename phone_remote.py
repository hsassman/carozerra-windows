"""Private media remote served through Tailscale Serve."""
import json
import secrets
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

from pathlib import Path

ROOT = Path(__file__).resolve().parent


def start(key, command):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 10

        def log_message(self, *args):
            pass

        def reply(self, code, body=b"", kind="text/plain"):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            if code != 204:
                self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def authorized(self):
            return secrets.compare_digest(self.headers.get("Authorization", "").encode(),
                                          ("Bearer " + key).encode())

        def do_GET(self):
            if self.path == "/":
                self.reply(200, (ROOT / "remote.html").read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/faceplate":
                self.reply(200, (ROOT / "web" / "pioneer.webp").read_bytes(), "image/webp")
            elif self.path == "/frame" and self.authorized():
                self.server.frame_requested.set()
                frame = self.server.frame
                self.reply(200 if frame else 204, frame, "image/jpeg")
            elif self.path == "/state" and self.authorized():
                self.reply(200, json.dumps(self.server.state).encode(), "application/json")
            else:
                self.reply(403)

        def do_POST(self):
            if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length", "0") != "0":
                self.close_connection = True
                return self.reply(400)
            if not self.authorized():
                return self.reply(403)
            prefix = "/control/"
            action = self.path.removeprefix(prefix)
            valid = {"previous", "next", "play_pause"} | {f"volume/{n}" for n in range(101)}
            if not self.path.startswith(prefix) or not (action in valid or
                    re.fullmatch(r"touch/(?:[0-9]{1,3}|1000)/(?:[0-9]{1,3}|1000)/-?(?:[0-9]{1,2}|100)", action)):
                return self.reply(400)
            command(action)
            self.reply(202)

    server = ThreadingHTTPServer(("127.0.0.1", 8765), Handler)
    server.frame_requested = Event()
    server.frame = b""
    server.state = {"title": "", "volume": None}
    Thread(target=server.serve_forever, daemon=True).start()
    return server
