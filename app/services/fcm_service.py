"""Firebase Cloud Messaging (HTTP v1) for the Android/iOS app.

Configured by ``FCM_SERVICE_ACCOUNT_JSON`` (the service-account JSON file
from Firebase → Project settings → Service accounts). Without it nothing
is sent. An OAuth access token is minted from the service account (signed
JWT, RS256) and cached until shortly before it expires.

``send`` never raises: it returns ``OK``, ``DEAD`` (the token is gone —
uninstalled app, expired, or not ours: delete it) or ``FAILED``.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

import httpx
import jwt

from app.config import settings

logger = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
CHANNEL_ID = "classup"

OK, DEAD, FAILED = "OK", "DEAD", "FAILED"


@dataclass(frozen=True)
class _Account:
    project_id: str
    client_email: str
    private_key: str
    token_uri: str


_cache: dict[str, object] = {}


def reset_cache() -> None:
    _cache.clear()


def _account() -> _Account | None:
    raw = (settings.fcm_service_account_json or "").strip()
    if not raw:
        return None
    cached = _cache.get("account")
    if cached is not None and _cache.get("raw") == raw:
        return cached  # type: ignore[return-value]
    try:
        data = json.loads(raw)
        acct = _Account(
            project_id=data["project_id"],
            client_email=data["client_email"],
            private_key=data["private_key"],
            token_uri=data.get("token_uri") or DEFAULT_TOKEN_URI,
        )
    except (ValueError, KeyError, TypeError):
        logger.error("FCM_SERVICE_ACCOUNT_JSON is not a valid service account file")
        return None
    _cache.clear()
    _cache.update(raw=raw, account=acct)
    return acct


def is_configured() -> bool:
    return _account() is not None


async def _access_token(client: httpx.AsyncClient, acct: _Account) -> str:
    token = _cache.get("access_token")
    if token and float(_cache.get("access_expires", 0)) > time.time() + 60:
        return token  # type: ignore[return-value]
    now = int(time.time())
    assertion = jwt.encode(
        {"iss": acct.client_email, "scope": SCOPE, "aud": acct.token_uri,
         "iat": now, "exp": now + 3600},
        acct.private_key, algorithm="RS256",
    )
    resp = await client.post(acct.token_uri, data={
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": assertion,
    })
    resp.raise_for_status()
    body = resp.json()
    _cache["access_token"] = body["access_token"]
    _cache["access_expires"] = now + int(body.get("expires_in", 3600))
    return body["access_token"]


def build_message(token: str, title: str, body: str, data: dict[str, str]) -> dict:
    return {
        "message": {
            "token": token,
            "notification": {"title": title[:200], "body": body[:1000]},
            "data": {k: str(v) for k, v in data.items()},
            "android": {
                "priority": "high",
                "notification": {"channel_id": CHANNEL_ID, "tag": data.get("tag") or None},
            },
            "apns": {"payload": {"aps": {"sound": "default"}}},
        }
    }


def _is_dead(status: int, payload: dict) -> bool:
    err = payload.get("error") or {}
    if status == 404 or err.get("status") == "NOT_FOUND":
        return True
    for detail in err.get("details") or []:
        if detail.get("errorCode") in ("UNREGISTERED", "SENDER_ID_MISMATCH"):
            return True
    # A token that isn't a token at all.
    return status == 400 and "registration token" in (err.get("message") or "").lower()


async def send(token: str, title: str, body: str, data: dict[str, str],
               *, client: httpx.AsyncClient | None = None) -> tuple[str, str | None]:
    """Send one message. Returns (OK|DEAD|FAILED, error text)."""
    acct = _account()
    if acct is None:
        return FAILED, "not configured"
    own = client is None
    client = client or httpx.AsyncClient(timeout=10)
    try:
        access = await _access_token(client, acct)
        message = build_message(token, title, body, data)
        message["message"]["android"]["notification"] = {
            k: v for k, v in message["message"]["android"]["notification"].items() if v
        }
        resp = await client.post(
            f"https://fcm.googleapis.com/v1/projects/{acct.project_id}/messages:send",
            json=message, headers={"Authorization": f"Bearer {access}"},
        )
        if resp.status_code == 200:
            return OK, None
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if resp.status_code == 401:
            _cache.pop("access_token", None)
        err = (payload.get("error") or {}).get("message") or resp.text[:300]
        return (DEAD if _is_dead(resp.status_code, payload) else FAILED), err[:500]
    except Exception as exc:  # noqa: BLE001 - a push must never break the caller
        logger.exception("FCM send failed")
        return FAILED, str(exc)[:500]
    finally:
        if own:
            await client.aclose()
