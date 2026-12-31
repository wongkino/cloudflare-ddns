import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .version import app_version

INDEX = Path(__file__).resolve().parent / "index.html"


class Handler(BaseHTTPRequestHandler):
    provider = None

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == "/api/status":
            payload = {**self.provider(), "version": app_version()}
            self.reply(json.dumps(payload, ensure_ascii=False).encode(), "application/json")
        elif path in {"/", "/index.html"}:
            self.reply(INDEX.read_bytes(), "text/html")
        else:
            self.send_error(404)

    def reply(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        return


def start(port, provider):
    Handler.provider = staticmethod(provider)
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, name="webui", daemon=True).start()
    return server
