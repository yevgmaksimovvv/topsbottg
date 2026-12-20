"""Deterministic, local-only upstream for the Nginx HTTP and Chromium checks."""
import base64
import json
import struct
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


def png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


PHOTO = (
    b"\x89PNG\r\n\x1a\n"
    + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    + png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
    + png_chunk(b"IEND", b"")
)
VOICE = base64.b64decode(
    "T2dnUwACAAAAAAAAAAB8rLP3AAAAAFkXjjQBE09wdXNIZWFkAQE4AYC7AAAAAABPZ2dTAAAAAAAAAAAAAHyss/cBAAAAgVS/"
    "aQE9T3B1c1RhZ3MMAAAATGF2ZjYxLjcuMTAzAQAAAB0AAABlbmNvZGVyPUxhdmM2MS4xOS4xMDEgbGlib3B1c09nZ1MAAEC/"
    "AAAAAAAAfKyz9wIAAAA5vckwEQ8ODg4ODg4ODg4ODg4ODg4OGAL5jsjhz5S+lx76gm6wGAIrLMOM2AvXBba9ENIYAissw4zY"
    "C9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvX"
    "Bba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2"
    "vRDSGAIrLMOM2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENJPZ2dTAACAfgEAAAAA"
    "AHyss/cDAAAAHw7+BxEODg4ODg4ODg4ODg4ODg4ODhgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAissw4zYC9cFtr0Q"
    "0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIY"
    "Aissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIr"
    "LMOM2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENJPZ2dTAADAPQIAAAAAAHyss/cE"
    "AAAAjhbikhEODg4ODg4ODg4ODg4ODg4ODhgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzD"
    "jNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAissw4zY"
    "C9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvX"
    "Bba9ENJPZ2dTAAR4kQIAAAAAAHyss/cFAAAAucVC7wgODg4ODg4ODhgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAiss"
    "w4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM"
    "2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL1wW2vRDSGAIrLMOM2AvXBba9ENIYAissw4zYC9cFtr0Q0hgCKyzDjNgL"
    "1wW2vRDSGAIrLMOM2AvXBba9ENI="
)
USER = {
    "id": 1, "telegram_id": 90001, "full_name": "Test recipient",
    "study_group_id": None, "study_group_name": None,
}


def message(message_id: int, kind: str, mime: str, content: bytes) -> dict:
    return {
        "id": message_id, "conversation_id": 11, "direction": "incoming",
        "kind": kind, "text": None, "caption": kind,
        "created_at": "2026-01-01T00:00:00Z", "author_admin_telegram_id": None,
        "telegram_message_id": message_id + 100, "reply_to_telegram_message_id": None,
        "delivery_status": None, "delivery_error_code": None,
        "attachment": {
            "kind": kind, "mime_type": mime, "size": len(content), "available": True,
            "filename": None, "width": 1, "height": 1, "duration": 1,
        },
    }


MESSAGES = [
    message(203, "photo", "image/png", PHOTO),
    message(205, "voice", "audio/ogg", VOICE),
]


class Upstream(BaseHTTPRequestHandler):
    def headers_for(self, status: int, mime: str, *, length: int | None = None, attachment: bool = False):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "private, no-store" if attachment else (
            "no-cache" if urlsplit(self.path).path == "/api/admin/events" else "no-store"
        ))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Pragma", "no-cache")
        if attachment:
            self.send_header("Content-Security-Policy", "sandbox")
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def respond(self, status: int, payload, mime: str = "application/json", *, attachment: bool = False):
        body = json.dumps(payload).encode() if mime == "application/json" else payload
        self.headers_for(status, mime, length=len(body), attachment=attachment)
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        if path == "/api/admin/events":
            if parse_qs(url.query).get("denied"):
                return self.respond(403, {"detail": "forbidden"})
            self.headers_for(200, "text/event-stream")
            self.wfile.write(b"event: ping\ndata: {}\n\n")
            self.wfile.flush()
            # Keep the connection open so the client must receive a streamed frame.
            time.sleep(30)
            return
        if path == "/api/admin/me":
            identity = self.headers.get("X-Telegram-Init-Data")
            if identity != "test-admin":
                return self.respond(403 if identity else 401, {"detail": "denied"})
            return self.respond(200, {"telegram_user_id": 123, "role": "owner"})
        if path in {
            "/api/admin/payouts", "/api/admin/study-groups",
            "/api/admin/admin-directory", "/api/admin/admin-invitations",
        }:
            return self.respond(200, [])
        if path == "/api/admin/users":
            return self.respond(200, {"items": [], "offset": 0, "limit": 50, "has_more": False})
        if path == "/api/admin/conversations/summary":
            return self.respond(200, {"unread_count": 0})
        if path == "/api/admin/conversations":
            return self.respond(200, {"items": [{
                "id": 11, "user": USER, "last_message": MESSAGES[-1],
                "last_message_at": MESSAGES[-1]["created_at"], "unread_count": 0,
            }], "next_cursor": None})
        if path == "/api/admin/conversations/11/messages":
            return self.respond(200, {"items": MESSAGES, "next_cursor": None})
        if path == "/api/admin/chat-messages/203/attachment":
            return self.respond(200, PHOTO, "image/png", attachment=True)
        if path == "/api/admin/chat-messages/205/attachment":
            return self.respond(200, VOICE, "audio/ogg", attachment=True)
        return self.respond(404, {"detail": "unexpected test route"})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/api/admin/events-token":
            return self.respond(200, {"expires_in": 60})
        if self.path == "/api/admin/conversations/11/read":
            return self.respond(200, {"unread_count": 0})
        return self.respond(404, {"detail": "unexpected test route"})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8000), Upstream).serve_forever()
