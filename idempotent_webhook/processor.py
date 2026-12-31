"""Apply a payment webhook once, however many times it is delivered.

Payment providers retry, and retries can arrive at the same moment. "Look it up,
then insert" lets two workers both find nothing. Here the primary key decides:
the claim and the money row are written in one transaction, so either both exist
or neither does.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import time
from contextlib import closing
from typing import Any, Callable

TOLERANCE_SECONDS = 300


class RejectedWebhook(ValueError):
    """The request is unsigned, altered, too old or malformed. Answer 400."""


def sign(secret: str, timestamp: int, body: bytes) -> str:
    return hmac.new(secret.encode(), b"%d." % timestamp + body, hashlib.sha256).hexdigest()


def verify(secret: str, header: str, body: bytes, now: float) -> None:
    """Check a `t=<unix time>,v1=<hex>` header, the format Stripe uses."""
    pairs = [part.strip().partition("=") for part in header.split(",")]
    times = [value for key, _, value in pairs if key == "t"]
    # A provider sends one v1 per active secret while a secret is being rotated.
    signatures = [value for key, _, value in pairs if key == "v1" and value.isascii()]

    if len(times) != 1 or not re.fullmatch(r"[0-9]{1,12}", times[0]) or not signatures:
        raise RejectedWebhook("malformed signature header")
    timestamp = int(times[0])
    if abs(now - timestamp) > TOLERANCE_SECONDS:
        raise RejectedWebhook("timestamp outside the allowed window")

    expected = sign(secret, timestamp, body).encode()
    if not any(hmac.compare_digest(expected, s.encode()) for s in signatures):
        raise RejectedWebhook("signature does not match")


def create_tables(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS webhook_events (id TEXT PRIMARY KEY, received_at REAL NOT NULL)")


def handle(
    db_path: str,
    secret: str,
    header: str,
    body: bytes,
    apply: Callable[[sqlite3.Connection, dict[str, Any]], None],
    now: float | None = None,
) -> bool:
    """Return True if this delivery did the work, False if it was a repeat.

    `apply` must write through the connection it is given. Work outside the
    database, such as an email or a call to another API, cannot join the
    transaction: queue it as a row here, or send the event id as that API's
    idempotency key.
    """
    now = time.time() if now is None else now
    verify(secret, header, body, now)
    try:
        event = json.loads(body)
        event_id = event["id"]
    except (ValueError, KeyError, TypeError):
        raise RejectedWebhook("body is not an event") from None
    if not isinstance(event_id, str) or not event_id:
        raise RejectedWebhook("event has no id")

    with closing(sqlite3.connect(db_path, timeout=10, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute(
            "INSERT INTO webhook_events VALUES (?, ?) ON CONFLICT DO NOTHING", (event_id, now)
        ).rowcount
        if claimed:
            apply(conn, event)
        conn.execute("COMMIT")  # an error above skips this, and closing rolls back
        return bool(claimed)
