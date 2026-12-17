"""Web Push to the user's phone (a Home Screen web app on iOS 16.4+, or any browser that supports push).

The notification says only what arrived ("ご依頼の件の結果が出ました"); the content stays in the app.
Push payloads are encrypted end to end, but the text is kept short anyway.
The VAPID key pair lives in the demo's runtime folder (mode 600), never in the repo.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("push")

RUN = Path(os.environ.get("TRADING_DEMO_HOME", Path.home() / ".trading-demo"))
DB = RUN / "market.db"
KEY = RUN / "vapid.pem"
# The server POSTs to the subscription's endpoint, so only the browsers' own push services are accepted.
PUSH_HOSTS = ("web.push.apple.com", "fcm.googleapis.com", "updates.push.services.mozilla.com",
              "notify.windows.com")
CONTACT = "mailto:noreply@example.com"  # required by the push services; deliberately not the user's address
MAX_SUBS = 10


def _db() -> sqlite3.Connection:
    con = sqlite3.connect(DB)
    con.execute("CREATE TABLE IF NOT EXISTS push_subs (endpoint TEXT PRIMARY KEY, sub TEXT NOT NULL, created REAL)")
    return con


def _vapid():
    from py_vapid import Vapid01
    if KEY.exists():
        return Vapid01.from_file(str(KEY))
    v = Vapid01()
    v.generate_keys()
    old = os.umask(0o077)
    try:
        v.save_key(str(KEY))
    finally:
        os.umask(old)
    return v


def public_key() -> str:
    """The applicationServerKey for PushManager.subscribe: the raw P-256 public point, base64url."""
    from cryptography.hazmat.primitives import serialization
    raw = _vapid().public_key.public_bytes(serialization.Encoding.X962,
                                           serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _ok_endpoint(url: str) -> bool:
    u = urlparse(url)
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)


def subscribe(sub: dict) -> bool:
    endpoint = str(sub.get("endpoint") or "")
    keys = sub.get("keys") or {}
    if not _ok_endpoint(endpoint) or not keys.get("p256dh") or not keys.get("auth"):
        return False
    clean = {"endpoint": endpoint, "keys": {"p256dh": str(keys["p256dh"]), "auth": str(keys["auth"])}}
    with _db() as con:
        con.execute("INSERT OR REPLACE INTO push_subs VALUES (?, ?, ?)", (endpoint, json.dumps(clean), time.time()))
        con.execute("DELETE FROM push_subs WHERE endpoint NOT IN "
                    "(SELECT endpoint FROM push_subs ORDER BY created DESC LIMIT ?)", (MAX_SUBS,))
    return True


def count() -> int:
    with _db() as con:
        return con.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0]


def send(title: str, body: str, url: str = "/") -> int:
    """Send to every subscription; drop the ones the push service says are gone. Blocking: run in an executor."""
    from pywebpush import WebPushException, webpush
    with _db() as con:
        subs = [json.loads(s) for (s,) in con.execute("SELECT sub FROM push_subs")]
    if not subs:
        return 0
    _vapid()  # make sure the key file exists
    payload = json.dumps({"title": title, "body": body, "url": url}, ensure_ascii=False)
    sent = 0
    for sub in subs:
        try:
            webpush(sub, payload, vapid_private_key=str(KEY), vapid_claims={"sub": CONTACT}, ttl=6 * 3600,
                    timeout=15)
            sent += 1
        except WebPushException as e:
            status = getattr(e.response, "status_code", None)
            log.warning("push failed (%s) for %s", status, urlparse(sub["endpoint"]).hostname)
            if status in (404, 410):
                with _db() as con:
                    con.execute("DELETE FROM push_subs WHERE endpoint = ?", (sub["endpoint"],))
        except Exception:  # noqa: BLE001 - one bad subscription must not stop the others
            log.exception("push error")
    return sent
