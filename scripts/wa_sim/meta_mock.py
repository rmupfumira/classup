"""A local stand-in for Meta's Graph API (design §21.5). Never forwards.

    python -m scripts.wa_sim.meta_mock [--callbacks]

- ``POST /{phone_number_id}/messages`` → ``{"messages":[{"id":"wamid.SIMOUT…"}]}``;
  ``POST /{phone_number_id}/media`` → ``{"id": "simmedia…"}``.
- Every request is appended to ``scripts/wa_sim/out/meta.jsonl``.
- ``POST /__control`` ``{"fail_next": {"status": 400, "code": 131047}}``
  makes the next send fail with that Meta error (``{"timeout": 5}`` sleeps).
- ``--callbacks``: after each accepted send, posts signed ``sent`` and
  ``delivered`` status callbacks to the app's webhook, echoing
  ``biz_opaque_callback_data`` (this tests *our* receipt matching; it says
  nothing about what Meta itself echoes — assumption A1).
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from scripts.wa_sim.common import (
    APP_PORT,
    MOCK_PORT,
    OUT,
    PHONE_NUMBER_ID,
    load_sim_env,
    sign,
)

LOG = OUT / "meta.jsonl"
_lock = threading.Lock()
_control: dict = {}


def _append(entry: dict) -> None:
    with _lock, LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _status_callback(app_secret: str, wamid: str, to: str, opaque: str | None) -> None:
    for status in ("sent", "delivered"):
        time.sleep(0.3)
        st = {"id": wamid, "status": status, "timestamp": str(int(time.time())),
              "recipient_id": to}
        if opaque:
            st["biz_opaque_callback_data"] = opaque
        body = json.dumps({"object": "whatsapp_business_account", "entry": [{"id": "SIMWABA",
                           "changes": [{"field": "messages", "value": {
                               "messaging_product": "whatsapp",
                               "metadata": {"phone_number_id": PHONE_NUMBER_ID},
                               "statuses": [st]}}]}]}, separators=(",", ":")).encode()
        try:
            httpx.post(f"http://127.0.0.1:{APP_PORT}/api/v1/whatsapp/webhook", content=body,
                       headers={"Content-Type": "application/json",
                                "X-Hub-Signature-256": sign(body, app_secret)}, timeout=10)
        except httpx.HTTPError:
            pass


class Handler(BaseHTTPRequestHandler):
    callbacks = False
    app_secret = ""

    def log_message(self, *_):   # quiet
        pass

    def _json(self, code: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        self._json(200, {"ok": True, "mock": "meta"})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        if self.path == "/__control":
            _control.update(json.loads(raw or b"{}"))
            return self._json(200, {"ok": True, "control": _control})
        ctype = self.headers.get("Content-Type", "")
        try:
            body = json.loads(raw) if "json" in ctype else {"bytes": len(raw), "type": ctype}
        except ValueError:
            body = {"bytes": len(raw)}
        entry = {"ts": time.time(), "path": self.path, "body": body}
        fail = _control.pop("fail_next", None)
        if _control.get("timeout"):
            time.sleep(float(_control.pop("timeout")))
        if fail:
            entry["failed"] = fail
            _append(entry)
            return self._json(int(fail.get("status", 400)), {"error": {
                "message": "simulated failure", "type": "OAuthException",
                "code": int(fail.get("code", 131000)), "fbtrace_id": "SIM"}})
        if self.path.endswith("/media"):
            mid = f"simmedia{uuid.uuid4().hex[:12]}"
            entry["media_id"] = mid
            _append(entry)
            return self._json(200, {"id": mid})
        wamid = f"wamid.SIMOUT{uuid.uuid4().hex}"
        entry["wamid"] = wamid
        _append(entry)
        self._json(200, {"messaging_product": "whatsapp",
                         "contacts": [{"input": body.get("to"), "wa_id": body.get("to")}],
                         "messages": [{"id": wamid}]})
        if self.callbacks and isinstance(body, dict) and body.get("to"):
            threading.Thread(target=_status_callback, daemon=True, args=(
                self.app_secret, wamid, body["to"], body.get("biz_opaque_callback_data"),
            )).start()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--callbacks", action="store_true")
    args = parser.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    Handler.callbacks = args.callbacks
    Handler.app_secret = load_sim_env()["WHATSAPP_APP_SECRET"]
    server = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), Handler)
    print(f"mock Meta on http://127.0.0.1:{MOCK_PORT} (log {LOG})", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
