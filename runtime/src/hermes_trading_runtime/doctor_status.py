"""Doctor status values, shared by the doctor and the boundary checks."""
from __future__ import annotations

import enum


class Status(str, enum.Enum):
    OK = "OK"
    WARN = "WARN"
    NOT_CONFIGURED = "NOT_CONFIGURED"
    UPSTREAM_PENDING = "UPSTREAM_PENDING"
    CONNECTION_FAILED = "CONNECTION_FAILED"
    ERROR = "ERROR"
