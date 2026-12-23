"""Shared utility functions for aw-export-timewarrior."""

from datetime import UTC, datetime, timedelta

import dateparser


def parse_datetime(dt_string: str) -> datetime:
    """
    Parse a datetime string in various formats.

    Supports:
    - ISO format: "2025-01-01T09:00:00Z"
    - Relative dates: "yesterday", "today", "tomorrow", "2 hours ago"
    - Simple format: "2025-01-01 09:00" (interpreted as local time)

    Args:
        dt_string: DateTime string to parse

    Returns:
        Timezone-aware datetime object (local timezone)
    """
    # Try ISO format first - this avoids Python 3.15 deprecation warnings
    # that dateparser triggers when it tries various strptime formats
    try:
        # Handle 'Z' suffix for UTC
        iso_string = dt_string.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_string)
        # Ensure timezone-aware (assume local if not specified)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt
    except ValueError:
        pass

    # Fall back to dateparser for relative dates and other formats
    dt = dateparser.parse(
        dt_string,
        settings={
            "RETURN_AS_TIMEZONE_AWARE": True,
            "TIMEZONE": "local",
            # Ensure year is always filled in to avoid Python 3.15 deprecation warning
            # about parsing dates without a year (see https://github.com/python/cpython/issues/70647)
            "PREFER_DATES_FROM": "current_period",
        },
    )

    if dt is None:
        raise ValueError(f"Unable to parse datetime string: {dt_string}")

    return dt


def normalize_timestamp(ts: str | datetime) -> datetime:
    """
    Normalize a timestamp to a timezone-aware datetime object.

    Args:
        ts: Timestamp as ISO string or datetime object

    Returns:
        Timezone-aware datetime object
    """
    if isinstance(ts, datetime):
        return ts
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def normalize_duration(dur: float | timedelta) -> timedelta:
    """
    Normalize a duration to a timedelta object.

    Args:
        dur: Duration as float (seconds) or timedelta

    Returns:
        timedelta object
    """
    if isinstance(dur, timedelta):
        return dur
    return timedelta(seconds=dur)


def get_event_range(event: dict) -> tuple[datetime, datetime]:
    """
    Get the start and end time of an event.

    Args:
        event: Event dictionary with 'timestamp' and 'duration' keys

    Returns:
        Tuple of (start, end) datetime objects
    """
    start = normalize_timestamp(event["timestamp"])
    duration = normalize_duration(event["duration"])
    end = start + duration
    return start, end


def subtract_ranges(
    start: datetime, end: datetime, holes: list[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    """The parts of [start, end] that no hole covers, in order."""
    parts = []
    for hole_start, hole_end in sorted(holes):
        if hole_start > start:
            parts.append((start, min(hole_start, end)))
        start = max(start, hole_end)
        if start >= end:
            return [(s, e) for s, e in parts if s < e]
    return [(s, e) for s, e in [*parts, (start, end)] if s < e]


def ts2str(ts: datetime, format: str = "%FT%H:%M:%S") -> str:
    """Format a datetime as a string in the local timezone."""
    return ts.astimezone().strftime(format)


def ts2timew(ts: datetime) -> str:
    """Format a datetime for a timew command, in UTC.

    Local time without an offset is ambiguous in the hour repeated when
    daylight saving time ends, and timew then takes the wrong one.
    """
    return ts.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def ts2strtime(ts: datetime | None) -> str:
    """Format a datetime as time-only string (HH:MM:SS)."""
    if not ts:
        return "XX:XX:XX"
    return ts2str(ts, "%H:%M:%S")


def effective_end(end: datetime | None) -> datetime:
    """End time to use in overlap math; an open (ongoing) interval has no end yet.

    Shared by every module doing interval-overlap math (compare.py,
    timew_tracker.py) so their "ongoing interval" sentinel can't diverge.
    """
    return end if end is not None else datetime.max.replace(tzinfo=UTC)


def strip_timew_hints(args: list[str]) -> list[str]:
    """Drop TimeWarrior hint tokens (leading ':') from command arguments.

    Hints such as ':adjust' and ':yes' are neither tags nor timestamps, so
    anything parsing a captured `timew` command back into tags and times has to
    remove them first.

    Args:
        args: Command arguments, e.g. ['work', '2026-09-10T08:00:00', ':adjust']

    Returns:
        The arguments with every hint token removed.
    """
    return [arg for arg in args if not arg.startswith(":")]
