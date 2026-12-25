from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any


def _clean(details: dict[str, Any] | None) -> dict[str, Any]:
    blocked = {"password", "pin", "access_token", "secret", "signature"}
    return {
        key: value
        for key, value in (details or {}).items()
        if key.lower() not in blocked
    }


async def append_audit(
    db: Any,
    *,
    user_id: str | None,
    event: str,
    outcome: str = "success",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    previous = await db.audit_events.find_one(sort=[("created_at", -1)])
    previous_hash = previous.get("hash", "") if previous else ""
    payload = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "event": event,
        "outcome": outcome,
        "details": _clean(details),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "previous_hash": previous_hash,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    payload["hash"] = hashlib.sha256(canonical.encode()).hexdigest()
    await db.audit_events.insert_one(payload)
    return {key: value for key, value in payload.items() if key != "_id"}
