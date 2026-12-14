"""Re-read the local schedule at each decision that could disrupt a browser session."""

import json
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from filelock import FileLock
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


CONFIG_INVALID = Block("EXAM_CONFIG_INVALID", "Check exam_mode in the private config.")
TIME_FORMAT = "%Y-%m-%d %H:%M"
MAX_EXAM = timedelta(hours=24)
MAX_REPEAT = timedelta(days=366)


class ExamBlocked(RuntimeError):
    def __init__(self, block: Block):
        self.block = block
        super().__init__(block.code)


CONFIG_ERRORS = (
    KeyError,
    OSError,
    TypeError,
    ValueError,
    OverflowError,
    ZoneInfoNotFoundError,
)


def _interval(exam: Exam, zone: ZoneInfo) -> tuple[datetime, datetime]:
    start, end = (
        datetime.strptime(value, TIME_FORMAT).replace(tzinfo=zone)
        for value in (exam.start, exam.end)
    )
    if end <= start:
        raise ValueError("The exam must end after it starts.")
    return start, end


def _load() -> tuple[dict, Schedule]:
    config = json.loads(oidc.CONFIG_PATH.read_text(encoding="utf-8"))
    return config, Schedule.model_validate(config["exam_mode"])


def describe() -> dict:
    """The schedule and what it blocks right now, without other config values."""
    block = protection()
    result = {"blocked_now": block is not None}
    if block:
        result |= {"code": block.code, "reason": block.reason, "blocked_until": block.until}
        if block.code == "EXAM_CONFIG_INVALID":
            return result
    schedule = _load()[1]
    if not schedule.enabled:
        result["warning"] = "Exam Mode is disabled in the config. These exams are not protected."
    elif not schedule.schedules:
        result["warning"] = "No exams are scheduled, so nothing is protected."
    return result | {
        "enabled": schedule.enabled,
        "timezone": schedule.timezone,
        "buffer_minutes": schedule.buffer_minutes,
        "exams": [exam.model_dump() for exam in schedule.schedules],
    }


def add_exam(name: str, start: str, end: str, repeat_weekly_until: str | None = None) -> dict:
    """Append one exam, or one per week. Nothing here can shorten or remove existing protection."""
    path = Path(oidc.CONFIG_PATH).resolve()
    with FileLock(path.with_name("config.lock"), timeout=10):
        config, schedule = _load()
        zone = ZoneInfo(schedule.timezone)
        exam = Exam(name=name, start=start, end=end)
        begins, ends = _interval(exam, zone)
        if ends - begins > MAX_EXAM:
            raise ValueError("An exam can last 24 hours at most. Add each session separately.")
        if ends <= datetime.now(zone):
            raise ValueError("The exam has already ended. Check the date.")
        last = date.fromisoformat(repeat_weekly_until) if repeat_weekly_until else begins.date()
        if not begins.date() <= last <= begins.date() + MAX_REPEAT:
            raise ValueError("The repeat must end within a year after the first date.")
        added = []
        while begins.date() <= last:
            exam = Exam(
                name=name, start=begins.strftime(TIME_FORMAT), end=ends.strftime(TIME_FORMAT)
            )
            if exam not in schedule.schedules:
                added.append(exam.model_dump())
            # Aware datetimes in one zone keep their wall-clock time when days are added.
            begins, ends = begins + timedelta(weeks=1), ends + timedelta(weeks=1)
        if not added:
            return {"status": "already_scheduled", **describe()}
        config["exam_mode"]["schedules"] += added
        # The file can hold a Microsoft session: keep it 0600 and never leave it half written.
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
            try:
                json.dump(config, tmp, indent=2, ensure_ascii=False)
                tmp.write("\n")
                tmp.close()
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    return {"status": "added", **describe()}


def protection(now: datetime | None = None) -> Block | None:
    try:
        schedule = _load()[1]
        zone = ZoneInfo(schedule.timezone)
        current = now.astimezone(zone) if now else datetime.now(zone)
        buffer = timedelta(minutes=schedule.buffer_minutes)
        windows = []
        for exam in schedule.schedules:
            start, end = _interval(exam, zone)
            windows.append((start - buffer, end + buffer, exam.name))
    except CONFIG_ERRORS:
        return CONFIG_INVALID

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
