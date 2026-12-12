"""Re-read the local schedule at each decision that could disrupt a browser session."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from . import oidc


class Exam(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=128)
    start: str
    end: str


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool
    buffer_minutes: StrictInt = Field(default=15, ge=0, le=1440)
    timezone: str
    schedules: list[Exam]


@dataclass(frozen=True)
class Block:
    code: str
    reason: str
    until: str | None = None


class ExamBlocked(RuntimeError):
    def __init__(self, block: Block):
        self.block = block
        super().__init__(block.code)


def protection(now: datetime | None = None) -> Block | None:
    try:
        config = json.loads(oidc.CONFIG_PATH.read_text(encoding="utf-8"))
        schedule = Schedule.model_validate(config["exam_mode"])
        zone = ZoneInfo(schedule.timezone)
        current = now.astimezone(zone) if now else datetime.now(zone)
        buffer = timedelta(minutes=schedule.buffer_minutes)
        windows = []
        for exam in schedule.schedules:
            start, end = (
                datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=zone)
                for value in (exam.start, exam.end)
            )
            if end <= start:
                raise ValueError("Invalid interval")
            windows.append((start - buffer, end + buffer, exam.name))
    except (KeyError, OSError, TypeError, ValueError, OverflowError, ZoneInfoNotFoundError):
        return Block("EXAM_CONFIG_INVALID", "Check exam_mode in the private config.")

    if schedule.enabled:
        # Consecutive buffered exams are one uninterrupted protection window.
        until = None
        names = []
        for start, end, name in sorted(windows):
            if start <= (until or current) and current < end:
                names.append(name)
                until = max(until or end, end)
        if until:
            return Block("EXAM_MODE_ACTIVE", ", ".join(names), until.isoformat())
    return None


def require_unblocked() -> None:
    if block := protection():
        raise ExamBlocked(block)
