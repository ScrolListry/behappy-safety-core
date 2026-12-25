from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone

SENSITIVE_PATTERN = re.compile(
    r"(?i)(access[-_ ]?token|authorization|password|secret|signature|api[-_ ]?key)"
    # `&` belongs in the terminator set: without it a match inside a query string
    # ran past the parameter boundary and swallowed every following parameter, so
    # `?api_key=x&page=2` redacted the page number too. Over-redaction destroys
    # the diagnostic value of the log line that justified keeping it at all.
    r"([\"'=:\s]+)([^,&\s\"}]+)"
)

# Credentials that live in a URL rather than in a `key=value` pair. The pattern
# above only matches labelled secrets, so it never saw these — httpx logs every
# request URL at INFO, and on 2026-07-31 the Telegram bot token was found sitting
# in plaintext in journald on the production VPS. That token controls the bot
# used for trade approvals.
URL_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # https://api.telegram.org/bot<id>:<token>/method
    re.compile(r"(?i)(api\.telegram\.org/bot)[^/\s\"']+"),
    # any scheme://user:password@host
    re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s:@\"']+:[^/\s@\"']+@"),
    # ?token=… &api_key=… &signature=… in a query string
    re.compile(
        r"(?i)([?&](?:access[-_]?token|token|api[-_]?key|key|secret|signature|sig|auth)=)"
        r"[^&\s\"']+"
    ),
    # AWS-style and generic long bearer values after "Bearer "
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{12,}"),
)


def _redact(value: str) -> str:
    value = SENSITIVE_PATTERN.sub(r"\1\2[REDACTED]", value)
    for pattern in URL_SECRET_PATTERNS:
        value = pattern.sub(r"\1[REDACTED]", value)
    return value


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": _redact(record.getMessage()),
        }
        if record.exc_info:
            payload["exception"] = _redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    # httpx logs the full request URL at INFO on EVERY call — that is how a
    # credential in a URL path reaches journald. The formatter now redacts those,
    # but defence in depth: the URLs carry no diagnostic value here, and a
    # 15-second worker tick makes them pure noise. Errors still surface.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
