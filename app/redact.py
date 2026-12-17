"""Keep API keys out of logs: aiohttp errors can carry a request URL with apikey=... in it."""
from __future__ import annotations

import logging
import re

SECRET = re.compile(r"(?i)((?:api_?key|token|key|secret)=)[^&\s'\"]+|(Bearer )[A-Za-z0-9._\-]+")


def redact(text: str) -> str:
    return SECRET.sub(lambda m: (m[1] or m[2]) + "***", text)


class Redact(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = redact(record.getMessage()), None
        if record.exc_info:
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


def install() -> None:
    for h in logging.getLogger().handlers:
        h.addFilter(Redact())
