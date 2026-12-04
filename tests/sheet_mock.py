"""
A local stand-in for the Job Queue sheet's Apps Script web app (sheet/apps_script.gs),
including Google's behavior of answering POST /exec with a 302 to a GET URL.
"""
import http.server
import json
import threading
import uuid
from urllib.parse import parse_qs, urlparse

COLUMNS = ["Status", "Apply link", "Job title", "Company", "Use resume", "Match", "Apply type",
           "H1B", "Location", "Posted", "Added (ET)", "Notes", "Job ID"]
KEYS = ["status", "apply_url", "title", "company", "use_resume", "match", "apply_ease",
        "h1b", "location", "posted", "added", "notes", "id"]


class MockSheet:
    def __init__(self, secret="test-secret", html_instead=False):
        self.secret = secret
        self.html_instead = html_instead
        self.rows: list[list[str]] = []
        self.append_calls = 0
        self._pending: dict[str, bytes] = {}
        mock = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                token = uuid.uuid4().hex
                mock._pending[token] = body
                self.send_response(302)
                self.send_header("Location", f"/echo?t={token}")
                self.end_headers()

            def do_GET(self):
                q = parse_qs(urlparse(self.path).query)
                body = mock._pending.pop((q.get("t") or [""])[0], None)
                if mock.html_instead:
                    out, ctype = b"<html>Sign in</html>", "text/html"
                elif body is None:
                    out, ctype = json.dumps({"ok": False, "error": "no request"}).encode(), "application/json"
                else:
                    out, ctype = json.dumps(mock.handle(json.loads(body))).encode(), "application/json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.end_headers()
                self.wfile.write(out)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/exec"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def handle(self, req: dict) -> dict:
        if req.get("secret") != self.secret:
            return {"ok": False, "error": "unauthorized"}
        if req.get("action") == "state":
            return {"ok": True, "headers": COLUMNS, "rows": [dict(zip(KEYS, r)) for r in self.rows]}
        if req.get("action") == "append":
            new = [[("" if c is None else str(c)) for c in r][:len(COLUMNS)] for r in req.get("rows", [])]
            self.rows.extend(new)
            self.append_calls += 1
            return {"ok": True, "appended": len(new), "total": len(self.rows)}
        return {"ok": False, "error": "unknown action"}

    def add_row(self, **kw):
        self.rows.append([str(kw.get(k, "")) for k in KEYS])

    def close(self):
        self.server.shutdown()
