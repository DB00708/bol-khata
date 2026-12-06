"""One result vocabulary for every operation (LLD section 2).

Ok, Duplicate(saved), Conflict(reason), Invalid(field), Refused(reason),
NotFound, Unavailable, RateLimited(retry_after), Unknown.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Ok:
    value: Any = None


@dataclass(frozen=True)
class Duplicate:
    saved: Any


@dataclass(frozen=True)
class Conflict:
    reason: str            # op_id_reused | in_progress | expired | superseded | already_final | clip_reused
    detail: Any = None


@dataclass(frozen=True)
class Invalid:
    field: str
    message: str = ""


@dataclass(frozen=True)
class Refused:
    reason: str


@dataclass(frozen=True)
class NotFound:
    what: str = ""


@dataclass(frozen=True)
class Unavailable:
    dependency: str


@dataclass(frozen=True)
class RateLimited:
    retry_after_s: float | None = None


@dataclass(frozen=True)
class Unknown:
    detail: str = ""


Result = Ok | Duplicate | Conflict | Invalid | Refused | NotFound | Unavailable | RateLimited | Unknown


# Outcomes that ride inside Ok for the confirm path (Service Contracts section 1)
@dataclass(frozen=True)
class Committed:
    entry: dict
    balance_paise: int
    text: str


@dataclass(frozen=True)
class Retry:
    reason: str            # unclear | mismatch
    attempts: int
    heard_amount_inr: int | None = None
    text: str = ""


@dataclass(frozen=True)
class Rejected:
    text: str


@dataclass(frozen=True)
class Clarify:
    question: str
    candidates: list[str] = field(default_factory=list)
