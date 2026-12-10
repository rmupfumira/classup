"""Apple Push Notification service (token auth, HTTP/2) for the iPhone app.

Configured by ``APNS_KEY_P8`` (text of the .p8 key from Apple Developer →
Keys), ``APNS_KEY_ID``, ``APNS_TEAM_ID`` and ``APNS_TOPIC`` (the app's
bundle id). Without a key nothing is sent. The provider JWT (ES256) is
cached for 50 minutes (Apple refuses tokens older than an hour and
throttles ones refreshed more often than every 20 minutes).

Builds from Xcode get *sandbox* device tokens, TestFlight / App Store
builds production ones; a token the production host calls
``BadDeviceToken`` is tried once on the sandbox host before it counts as
dead.

``send`` never raises: it returns ``OK``, ``DEAD`` (delete the token) or
``FAILED`` - the same contract as ``fcm_service.send``.
"""

from __future__ import annotations

import logging
import time

import httpx
import jwt

from app.config import settings

logger = logging.getLogger(__name__)

PRODUCTION = "https://api.push.apple.com"
SANDBOX = "https://api.sandbox.push.apple.com"
TOKEN_TTL = 50 * 60

OK, DEAD, FAILED = "OK", "DEAD", "FAILED"

_cache: dict[str, object] = {}


def reset_cache() -> None:
    _cache.clear()


def _key() -> str:
    # Railway variables often turn newlines into literal "\n".
    return (settings.apns_key_p8 or "").strip().replace("\\n", "\n")


def is_configured() -> bool:
    return bool(_key() and settings.apns_key_id and settings.apns_team_id and settings.apns_topic)


def _provider_token() -> str:
    tok = _cache.get("jwt")
    if tok and float(_cache.get("jwt_at", 0)) > time.time() - TOKEN_TTL:
        return tok  # type: ignore[return-value]
    now = int(time.time())
    tok = jwt.encode({"iss": settings.apns_team_id, "iat": now}, _key(),
                     algorithm="ES256", headers={"kid": settings.apns_key_id})
    _cache.update(jwt=tok, jwt_at=now)
    return tok


def build_payload(title: str, body: str, data: dict[str, str]) -> dict:
    payload: dict = {
        "aps": {
            "alert": {"title": title[:200], "body": body[:1000]},
            "sound": "default",
            **({"thread-id": data["tag"]} if data.get("tag") else {}),
        },
    }
    # Custom keys ride next to "aps"; the app reads data.url on tap.
    payload.update({k: str(v) for k, v in data.items()})
    return payload


async def _post(client: httpx.AsyncClient, host: str, token: str, payload: dict,
                collapse: str | None) -> httpx.Response:
    headers = {
        "authorization": f"bearer {_provider_token()}",
        "apns-topic": settings.apns_topic,
        "apns-push-type": "alert",
        "apns-priority": "10",
    }
    if collapse:
        headers["apns-collapse-id"] = collapse[:64]
    return await client.post(f"{host}/3/device/{token}", json=payload, headers=headers)


def _reason(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("reason") or resp.status_code)
    except ValueError:
        return str(resp.status_code)


async def send(token: str, title: str, body: str, data: dict[str, str],
               *, client: httpx.AsyncClient | None = None) -> tuple[str, str | None]:
    """Send one alert. Returns (OK|DEAD|FAILED, error text)."""
    if not is_configured():
        return FAILED, "not configured"
    own = client is None
    client = client or httpx.AsyncClient(http2=True, timeout=10)
    payload = build_payload(title, body, data)
    try:
        resp = await _post(client, PRODUCTION, token, payload, data.get("tag"))
        if resp.status_code == 400 and _reason(resp) == "BadDeviceToken":
            resp = await _post(client, SANDBOX, token, payload, data.get("tag"))
        if resp.status_code == 200:
            return OK, None
        reason = _reason(resp)
        if resp.status_code == 403 and reason in ("ExpiredProviderToken", "InvalidProviderToken"):
            _cache.pop("jwt", None)
        dead = resp.status_code == 410 or reason in ("BadDeviceToken", "Unregistered",
                                                     "DeviceTokenNotForTopic")
        return (DEAD if dead else FAILED), reason[:500]
    except Exception as exc:  # noqa: BLE001 - a push must never break the caller
        logger.exception("APNs send failed")
        return FAILED, str(exc)[:500]
    finally:
        if own:
            await client.aclose()
