"""Clock and login/logout rules for classroom teachers.

Pure functions: schedule windows, whether the menu or a new outing is allowed,
who is logged in, and the period record for a finished period. No I/O.
"""

from __future__ import annotations

from datetime import datetime, date, time
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

UNCLAIMED = "unclaimed"

# Schedule entry: (name, (start_h, start_m), (end_h, end_m))
# Also accepts (name, time, time) from PERIODS / Firebase.
ScheduleEntry = Tuple
Event = Dict[str, object]


def _as_time(value) -> time:
    if isinstance(value, time):
        return value
    if isinstance(value, tuple) and len(value) >= 2:
        return time(int(value[0]), int(value[1]))
    raise TypeError(f"Unsupported schedule time: {value!r}")


def _period_windows(now: datetime, schedule: Sequence[ScheduleEntry]) -> List[Tuple[object, datetime, datetime]]:
    windows = []
    for name, start, end in schedule:
        start_t = _as_time(start)
        end_t = _as_time(end)
        start_dt = now.replace(hour=start_t.hour, minute=start_t.minute, second=0, microsecond=0)
        end_dt = now.replace(hour=end_t.hour, minute=end_t.minute, second=0, microsecond=0)
        windows.append((name, start_dt, end_dt))
    return windows


def _normalize_period_label(name) -> str:
    if isinstance(name, int):
        return f"Period {name}"
    return str(name)


def classify_clock(now: datetime, schedule: Sequence[ScheduleEntry]) -> str:
    """Return the period name, Passing, Before School, or After School."""
    if not schedule:
        return "After School"
    periods = _period_windows(now, schedule)
    for idx, (name, start_dt, end_dt) in enumerate(periods):
        if start_dt <= now < end_dt:
            return _normalize_period_label(name)
        if idx < len(periods) - 1:
            next_start = periods[idx + 1][1]
            if end_dt <= now < next_start:
                return "Passing"
    if now < periods[0][1]:
        return "Before School"
    if now >= periods[-1][2]:
        return "After School"
    return "Passing"


def school_day_open(now: datetime, schedule: Sequence[ScheduleEntry]) -> bool:
    """True from the first bell through the end of the last period."""
    if not schedule:
        return False
    periods = _period_windows(now, schedule)
    return periods[0][1] <= now < periods[-1][2]


def teacher_menu_allowed(now: datetime, schedule: Sequence[ScheduleEntry]) -> bool:
    return school_day_open(now, schedule)


def student_outing_allowed(now: datetime, schedule: Sequence[ScheduleEntry]) -> bool:
    """True only while a scheduled period is running, not during passing."""
    label = classify_clock(now, schedule)
    return label not in ("Before School", "After School", "Passing", "")


def parse_event_time(value) -> datetime:
    if isinstance(value, datetime):
        return value
    text = str(value).strip().replace(" ", "T")
    return datetime.fromisoformat(text)


def _sort_events(events: Iterable[Event]) -> List[Event]:
    return sorted(events, key=lambda e: (parse_event_time(e["at"]), str(e.get("id") or "")))


def teacher_from_event(event: Optional[Event]) -> Optional[Dict[str, str]]:
    if not event:
        return None
    action = str(event.get("action") or "").lower()
    if action != "login":
        return None
    uid = str(event.get("teacher_uid") or "").strip()
    name = str(event.get("teacher_name") or "").strip()
    if not uid and not name:
        return None
    return {"teacher_uid": uid, "teacher_name": name}


def logged_in_teacher(
    events: Iterable[Event],
    *,
    as_of: Optional[datetime] = None,
    school_day: Optional[date] = None,
) -> Optional[Dict[str, str]]:
    """Latest login/logout wins. Events from a previous calendar day do not count."""
    day = school_day
    if day is None and as_of is not None:
        day = as_of.date()
    current = None
    for event in _sort_events(events):
        at = parse_event_time(event["at"])
        if as_of is not None and at > as_of:
            break
        if day is not None and at.date() != day:
            continue
        action = str(event.get("action") or "").lower()
        if action == "login":
            current = teacher_from_event(event)
        elif action == "logout":
            current = None
    return current


def last_teacher_during_period(
    events: Iterable[Event],
    period_start: datetime,
    period_end: datetime,
) -> Optional[Dict[str, str]]:
    """Last teacher logged in at any moment in [period_start, period_end).

    Carry-in at period_start counts. A logout before period_end keeps that
    teacher on the record. A login after period_end does not rewrite it.
    """
    ordered = _sort_events(events)
    current: Optional[Dict[str, str]] = None
    last_seen: Optional[Dict[str, str]] = None

    for event in ordered:
        at = parse_event_time(event["at"])
        if at >= period_start:
            break
        action = str(event.get("action") or "").lower()
        if action == "login":
            current = teacher_from_event(event)
        elif action == "logout":
            current = None

    if current is not None:
        last_seen = current

    for event in ordered:
        at = parse_event_time(event["at"])
        if at < period_start:
            continue
        if at >= period_end:
            break
        action = str(event.get("action") or "").lower()
        if action == "login":
            current = teacher_from_event(event)
            if current is not None:
                last_seen = current
        elif action == "logout":
            current = None

    return last_seen


def period_record(
    events: Iterable[Event],
    *,
    classroom_id: str,
    period_name,
    period_start: datetime,
    period_end: datetime,
) -> Dict[str, object]:
    """One row for a finished period: teacher or unclaimed."""
    teacher = last_teacher_during_period(events, period_start, period_end)
    row = {
        "date": period_start.date().isoformat(),
        "classroom_id": classroom_id or "",
        "period": _normalize_period_label(period_name),
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "teacher_uid": "",
        "teacher_name": UNCLAIMED,
        "unclaimed": True,
    }
    if teacher:
        row["teacher_uid"] = teacher.get("teacher_uid") or ""
        row["teacher_name"] = teacher.get("teacher_name") or UNCLAIMED
        row["unclaimed"] = not bool(teacher.get("teacher_name") or teacher.get("teacher_uid"))
        if teacher.get("teacher_name") or teacher.get("teacher_uid"):
            row["unclaimed"] = False
            if not row["teacher_name"]:
                row["teacher_name"] = row["teacher_uid"]
    return row


def period_window_for_name(
    now: datetime,
    schedule: Sequence[ScheduleEntry],
    period_name,
) -> Optional[Tuple[datetime, datetime]]:
    """Return (start, end) for the named period on now's date."""
    target = _normalize_period_label(period_name)
    for name, start_dt, end_dt in _period_windows(now, schedule):
        if _normalize_period_label(name) == target:
            return start_dt, end_dt
    return None


def finished_period(
    previous_label: Optional[str],
    current_label: str,
    now: datetime,
    schedule: Sequence[ScheduleEntry],
) -> Optional[Tuple[object, datetime, datetime]]:
    """If the clock just left a scheduled period, return that period's window."""
    if not previous_label or previous_label in ("Before School", "After School", "Passing", ""):
        return None
    if previous_label == current_label:
        return None
    # Left a period for passing, another period, or after school.
    for name, start_dt, end_dt in _period_windows(now, schedule):
        if _normalize_period_label(name) == previous_label:
            return name, start_dt, end_dt
    return None


def should_reset_for_new_day(previous_day: Optional[date], current_day: date) -> bool:
    """True when the calendar day advanced and yesterday's login must clear."""
    if previous_day is None:
        return False
    return current_day > previous_day


def migrate_device_teacher_card(
    shared_cards: Dict[str, str],
    *,
    teacher_card_uid: str,
    teacher_name: str,
) -> Dict[str, str]:
    """Copy a device's enrolled card into the shared set without renaming.

    If the card is already present under another name, keep the existing name.
    """
    result = dict(shared_cards or {})
    uid = str(teacher_card_uid or "").strip()
    name = str(teacher_name or "").strip()
    if not uid:
        return result
    if uid in result:
        return result
    if name:
        result[uid] = name
    else:
        result[uid] = uid
    return result
