"""Airah AI report endpoint for Vercel (Python serverless function).

POST /api/report  {"message": "...", "timestamp": 1234567890}
-> {"ok": true}

Used by the in-app Report button on AI replies (Play Store AI policy).
There is no database on serverless: the report is logged to the
function logs for review and acknowledged. Network failures are
ignored gracefully by the app, so this endpoint always answers 200
for valid JSON and 400 for an unreadable body.

Only the Python standard library is used (no requirements.txt needed).
"""

import json
from http.server import BaseHTTPRequestHandler


class handler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(200, {})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"detail": "Invalid JSON body"})
        message = data.get("message", "")
        timestamp = data.get("timestamp", 0)
        print(
            "REPORT ts=%s len=%d msg=%.500s" % (timestamp, len(str(message)), str(message)),
            flush=True,
        )
        self._send(200, {"ok": True})
