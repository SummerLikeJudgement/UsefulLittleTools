"""Turn the portal's room schedules into bookable time ranges."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from config import BEIJING


@dataclass(frozen=True)
class Slot:
    start: time
    end: time


def _number(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _date_time(value: Any, day: date) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            timestamp = value / 1000 if abs(value) >= 100_000_000_000 else value
            return datetime.fromtimestamp(timestamp, BEIJING).replace(tzinfo=None)
        except (ValueError, OverflowError, OSError):
            return None
    if not isinstance(value, str):
        return None
    value = value.strip().replace("/", "-")
    if value in {"24:00", "24:00:00"}:
        return datetime.combine(day + timedelta(days=1), time.min)
    try:
        result = datetime.combine(day, time.fromisoformat(value))
    except ValueError:
        try:
            result = datetime.fromisoformat(value)
        except ValueError:
            return None
    if result.tzinfo is not None:
        result = result.astimezone(BEIJING)
    return result.replace(tzinfo=None)


def _periods(row: dict[str, Any], day: date, fixed: bool) -> list:
    scopes = row.get("timeScopeOpenInfo")
    if fixed and isinstance(scopes, list):
        if len(scopes) == 7:
            scope = scopes[day.weekday()]
        elif len(scopes) == 1:
            scope = scopes[0]
        else:
            return []
        if not isinstance(scope, dict):
            return []
        if scope.get("openStart") and scope["openStart"] == scope.get("openEnd"):
            return []
        return scope.get("openTimeList") or []
    periods = row.get("openTimes")
    if isinstance(periods, list):
        return periods
    if fixed:
        return []
    return [{"openStartTime": row.get("openStart"), "openEndTime": row.get("openEnd")}]


def _bounds(
    day: date, now: datetime, rule: dict[str, Any]
) -> tuple[datetime, datetime, datetime]:
    midnight = datetime.combine(day, time.min)
    lower, upper = max(midnight, now), midnight + timedelta(days=1)
    latest_start = upper
    delay = _number(rule.get("latestResvTime"))
    if delay > 0:
        soonest = now + timedelta(minutes=delay)
        if delay % 1440 == 0:
            soonest = datetime.combine(soonest.date(), time.min)
        lower = max(lower, soonest)

    if rule.get("earliestResvTime") is not None:
        horizon = _number(rule["earliestResvTime"])
        farthest = now + timedelta(minutes=horizon)
        if horizon % 1440 == 0:
            release = _number(rule.get("laterLineTime"))
            if release and now.hour * 100 + now.minute < release:
                farthest -= timedelta(days=1)
            farthest = datetime.combine(farthest.date() + timedelta(days=1), time.min)
            upper = min(upper, farthest)
        elif farthest.date() == day:
            latest_start = farthest
            maximum = _number(rule.get("maxResvTime"))
            if maximum > 0:
                upper = min(upper, farthest + timedelta(minutes=maximum))
        elif farthest.date() < day:
            upper = midnight
    return lower, latest_start, upper


def _released_fixed_day(row: dict[str, Any], day: date, now: datetime) -> bool:
    deadline = _date_time(row.get("deadlineTime"), day)
    if deadline is None:
        return True
    if day > deadline.date():
        return False
    start_of_week = _date_time(row.get("startDayOfWeek"), day)
    release = _number(row["resvRule"].get("laterLineTime"))
    if start_of_week is None or not (0 <= release // 100 < 24 and release % 100 < 60):
        return True
    opens_at = datetime.combine(start_of_week.date(), time(release // 100, release % 100))
    return now >= opens_at or day <= deadline.date() - timedelta(days=7)


def _blocked_periods(
    row: dict[str, Any], day: date, rule: dict[str, Any]
) -> list[tuple[datetime, datetime]]:
    periods = []
    buffer = timedelta(minutes=max(0, _number(rule.get("freezingTime"))))
    for key in ("resvInfo", "cls"):
        for item in row.get(key) or []:
            if not isinstance(item, dict) or _number(item.get("resvStatus")) & 128:
                continue
            start = _date_time(item.get("startTime") or item.get("start"), day)
            end = _date_time(item.get("endTime") or item.get("end"), day)
            if start is not None and end is not None and start < end:
                margin = buffer if key == "resvInfo" else timedelta()
                periods.append((start - margin, end + margin))
    return sorted(periods)


def _available_ranges(
    row: dict[str, Any], day: date, now: datetime, *, fixed: bool = False
) -> set[tuple[Slot, bool]]:
    if row.get("onlyView") or not isinstance(row.get("resvRule"), dict):
        return set()
    if now.tzinfo is not None:
        now = now.astimezone(BEIJING).replace(tzinfo=None)

    rule = row["resvRule"]
    if fixed and row.get("deadlineTime"):
        if not _released_fixed_day(row, day, now):
            return set()
        lower, latest_start, upper = _bounds(day, now, {})
    else:
        lower, latest_start, upper = _bounds(day, now, rule)
    blocked = _blocked_periods(row, day, rule)
    minimum = timedelta(minutes=max(1, _number(rule.get("minResvTime"))))
    maximum = _number(rule.get("maxResvTime"))
    step = timedelta(minutes=max(1, _number(rule.get("timeInterval"))))
    limit = datetime.combine(day + timedelta(days=1), time.min)
    upper = min(upper, limit - timedelta(minutes=1))
    slots: set[tuple[Slot, bool]] = set()
    periods = _periods(row, day, fixed)
    whole_slots = fixed or (periods and isinstance(periods[0], dict) and _number(periods[0].get("openLimit")) & 2)
    for period in periods:
        if not isinstance(period, dict) or period.get("isBefore") or period.get("isUsed"):
            continue
        start = _date_time(period.get("openStartTime"), day)
        end = _date_time(period.get("openEndTime"), day)
        if start is None or end is None or start >= end or end <= lower:
            continue
        if whole_slots:
            duration = end - start
            if fixed and (duration < minimum or maximum > 0 and duration > timedelta(minutes=maximum)):
                continue
            if lower <= start <= latest_start and end <= upper and not any(
                start < blocked_end and blocked_start < end
                for blocked_start, blocked_end in blocked
            ):
                slots.add((Slot(start.time(), end.time()), True))
            continue
        end = min(end, upper)
        # The portal builds its start/end options in increments from each free gap.
        for blocked_start, blocked_end in [*blocked, (end, end)]:
            if blocked_end <= start and blocked_start < end:
                continue
            gap_end = min(end, blocked_start)
            offset, remainder = divmod(max(start, lower) - start, step)
            aligned_start = start + (offset + bool(remainder)) * step
            aligned_end = start + ((gap_end - start) // step) * step
            if aligned_start <= latest_start and aligned_end - aligned_start >= minimum:
                slots.add((Slot(aligned_start.time(), aligned_end.time()), False))
            if blocked_start >= end:
                break
            start = max(start, blocked_end)
    return slots


def available_slots(
    row: dict[str, Any], day: date, now: datetime, *, fixed: bool = False
) -> tuple[Slot, ...]:
    slots = {slot for slot, _ in _available_ranges(row, day, now, fixed=fixed)}
    return tuple(sorted(slots, key=lambda slot: (slot.start, slot.end)))


def booking_slot_available(
    row: dict[str, Any],
    day: date,
    now: datetime,
    start: time,
    end: time,
    *,
    fixed: bool = False,
) -> bool:
    rule = row.get("resvRule")
    if start >= end or not isinstance(rule, dict):
        return False
    minimum = _number(rule.get("minResvTime"))
    maximum = _number(rule.get("maxResvTime"))
    step = _number(rule.get("timeInterval"))
    starts_at = datetime.combine(day, start)
    minutes = (datetime.combine(day, end) - starts_at).total_seconds() / 60
    local_now = now.astimezone(BEIJING).replace(tzinfo=None) if now.tzinfo else now
    _, latest_start, _ = _bounds(day, local_now, rule)
    step_seconds = step * 60
    for slot, whole_slot in _available_ranges(row, day, now, fixed=fixed):
        if whole_slot:
            if slot == Slot(start, end):
                return True
            continue
        offset = (starts_at - datetime.combine(day, slot.start)).total_seconds()
        aligned = step <= 1 or (minutes % step == 0 and offset % step_seconds == 0)
        if (
            slot.start <= start < end <= slot.end
            and starts_at <= latest_start
            and minimum <= minutes
            and (maximum <= 0 or minutes <= maximum)
            and aligned
        ):
            return True
    return False
