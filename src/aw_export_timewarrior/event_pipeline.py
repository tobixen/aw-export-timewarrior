"""Event pipeline for processing ActivityWatch events.

This module handles the fetching, filtering, merging, and preparation
of events from ActivityWatch before they are processed for tag extraction.
"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from .aw_client import LATE_ANSWER_REACH
from .output import user_output
from .utils import get_event_range, normalize_duration, normalize_timestamp, subtract_ranges

logger = logging.getLogger(__name__)

# Default threshold for considering window events stale (5 minutes)
DEFAULT_STALE_EVENTS_THRESHOLD = timedelta(minutes=5)

# How far beyond the range edges overlapping_event_bounds() looks per round.
EDGE_EVENT_REACH = timedelta(days=1)


def overlapping_event_bounds(
    event_fetcher, start: datetime, end: datetime
) -> tuple[datetime, datetime]:
    """Widen [start, end] to the whole afk-status and ask-away events crossing its edges.

    Both statuses count: a work session crossing midnight is taken in whole
    as well as a night away.  So do the lid watcher's closed-lid, locked-screen
    and suspend periods, which the pipeline merges into the AFK periods: the afk watcher
    records nothing during a suspend, and without them a night's later
    afk-prompt answers are never fetched.  Boot gaps do not count; they may
    run on all day.  The lid periods count even where the pipeline is set to
    ignore lid events or short ones: a wider range costs only a few more
    events looked at.

    A day's import must not cut a night's AFK period at midnight: the part
    before midnight carries the same afk-prompt answer, and without it the
    pipeline sees no AFK period at all.  aw-server clips events to the queried
    range, so an event reaching the edge of one round's query is fetched again
    from further out in the next.  The end never moves past now.
    """
    afk_bucket = event_fetcher.bucket_by_client["aw-watcher-afk"][0]
    ask_away_bucket = event_fetcher.get_ask_away_bucket()
    lid_bucket = event_fetcher.get_lid_bucket()
    end_cap = max(end, datetime.now(UTC))
    while True:
        query = (start - EDGE_EVENT_REACH, min(end + EDGE_EVENT_REACH, end_cap))
        events = EventPipeline._merge_consecutive_afk_events(
            event_fetcher.get_events(afk_bucket, *query, use_cache=False)
        )
        # Answers to one split touch: each starts where the one before ends.
        # One starting (or ending) exactly at an edge still belongs to the
        # chain, which is finite, so it counts as crossing the edge.
        answers = (
            [
                get_event_range(e)
                for e in event_fetcher.get_events(ask_away_bucket, *query, use_cache=False)
            ]
            if ask_away_bucket
            else []
        )
        if lid_bucket:
            events += [
                e
                for e in event_fetcher.get_events(lid_bucket, *query, use_cache=False)
                if (
                    e["data"].get("lid_state") == "closed"
                    or e["data"].get("suspend_state") == "suspended"
                    or e["data"].get("lock_state") == "locked"
                )
                and not e["data"].get("boot_gap", False)
            ]
        ranges = [get_event_range(e) for e in events]
        new_start = min(
            [start]
            + [s for s, e in ranges if s < start < e]
            + [s for s, e in answers if s < start <= e]
        )
        new_end = min(
            end_cap,
            max(
                [end]
                + [e for s, e in ranges if s < end < e]
                + [e for s, e in answers if s <= end < e]
            ),
        )
        if (new_start, new_end) == (start, end):
            return start, end
        start, end = new_start, new_end


class _PreparedBatch(NamedTuple):
    """Memoized batch-mode preparation, keyed by the range it was prepared for."""

    prepare_start: datetime | None
    end_time: datetime | None
    prepared_events: list[tuple[datetime, dict]]
    ask_away_events: list[dict]


@dataclass
class EventPipelineConfig:
    """Configuration for the event pipeline.

    Attributes:
        enable_afk_gap_workaround: Fill gaps between AFK events with synthetic AFK
        enable_lid_events: Process lid events from aw-watcher-lid
        min_lid_duration: Minimum lid event duration to process (seconds)
        min_recording_interval: Minimum interval for synthetic AFK events (seconds)
        max_mixed_interval: Filter out short AFK events below this duration (seconds)
    """

    enable_afk_gap_workaround: bool = True
    enable_lid_events: bool = True
    min_lid_duration: float = 10.0
    min_recording_interval: float = 90.0
    max_mixed_interval: float = 240.0

    @classmethod
    def from_config(cls, config: dict) -> "EventPipelineConfig":
        """Create pipeline config from application config dict."""
        return cls(
            enable_afk_gap_workaround=config.get("enable_afk_gap_workaround", True),
            enable_lid_events=config.get("enable_lid_events", True),
            min_lid_duration=config.get("tuning", {}).get("min_lid_duration", 10.0),
            min_recording_interval=config.get("tuning", {}).get("min_recording_interval", 90.0),
            max_mixed_interval=config.get("tuning", {}).get("max_mixed_interval", 240.0),
        )


@dataclass
class EventPipeline:
    """Processes events from ActivityWatch through various pipeline stages.

    The pipeline handles:
    - Fetching events from AFK, window, and lid watchers
    - Applying AFK gap workaround for Wayland issues
    - Merging lid events with AFK events
    - Splitting window events at AFK boundaries
    - Filtering and sorting events

    Attributes:
        event_fetcher: EventFetcher instance for accessing ActivityWatch data
        pipeline_config: Configuration for pipeline behavior
        last_tick: Start time for event queries (usually last processed time)
        end_time: End time for event queries (None for live monitoring)
        start_time: Start time for batch processing (None for live monitoring)
    """

    event_fetcher: object  # EventFetcher
    pipeline_config: EventPipelineConfig
    last_tick: datetime | None = None
    end_time: datetime | None = None
    start_time: datetime | None = None

    # Internal state
    _prepared_batch: _PreparedBatch | None = field(default=None, init=False, repr=False)
    _ask_away_events: list = field(default_factory=list, init=False, repr=False)
    _last_stale_warning: datetime | None = field(default=None, init=False, repr=False)
    _stale_warning_interval: timedelta = field(
        default_factory=lambda: timedelta(minutes=5), init=False, repr=False
    )

    @property
    def is_live(self) -> bool:
        """Whether new events may still arrive in the range."""
        return self.end_time is None or self.end_time > datetime.now(UTC)

    def fetch_and_prepare_events(self) -> tuple[list, dict | None]:
        """Fetch, filter, merge, and sort events from ActivityWatch.

        In batch mode (a closed, past range) the underlying data is immutable,
        so the expensive preparation (fetch, AFK gap workaround, heartbeat
        merge, lid merge, window-split, sort) runs once for the whole range and
        later calls — triggered by find_next_activity()'s AFK-transition early
        returns — are served by filtering the memoized result on the advanced
        last_tick.

        The memo is only valid when the range is genuinely closed: end_time set
        AND already in the past. A future end_time (e.g. the bounded live sync
        `sync --from <past> --to <future>`) is still an open range — new
        heartbeats keep arriving — so it must re-run the pipeline each call, or
        it would freeze the first-tick snapshot and stop early
        (CODE_REVIEW_2026-07-12.md #8). Note "start and end both set" is *not*
        the right discriminator: that batch invocation also covers the future
        case; only end_time <= now guarantees immutability.

        Returns:
            Tuple of (completed_events, current_event):
            - completed_events: List of finished events to process
            - current_event: The ongoing event (or None)
        """
        if not self.is_live:
            return self._fetch_batch_memoized(), None
        return self._run_pipeline()

    def _fetch_batch_memoized(self) -> list:
        """Serve batch-mode events from the memoized full-range preparation.

        The pipeline is prepared once starting from the first call's
        last_tick; subsequent calls only see events ending after the (always
        advancing) last_tick — the same filter _run_pipeline applies — without
        re-running the merge/split/sort stages.  A last_tick before the
        prepared range (should not happen: last_tick is monotonic) or a
        changed end_time forces re-preparation.
        """
        cached = self._prepared_batch
        if (
            cached is None
            or cached.end_time != self.end_time
            or (
                cached.prepare_start is not None
                and (self.last_tick is None or self.last_tick < cached.prepare_start)
            )
        ):
            events, _current = self._run_pipeline()
            self._prepared_batch = _PreparedBatch(
                prepare_start=self.last_tick,
                end_time=self.end_time,
                prepared_events=[(get_event_range(e)[1], e) for e in events],
                ask_away_events=list(self._ask_away_events),
            )
            return events

        if self.last_tick is None:
            self._ask_away_events = list(cached.ask_away_events)
            return [event for _event_end, event in cached.prepared_events]
        # Ask-away events use get_events()'s overlap semantics (end >= start
        # of the query range); prepared events use _run_pipeline's strict
        # end > last_tick filter.
        self._ask_away_events = [
            a for a in cached.ask_away_events if get_event_range(a)[1] >= self.last_tick
        ]
        return [event for event_end, event in cached.prepared_events if event_end > self.last_tick]

    def _run_pipeline(self) -> tuple[list, dict | None]:
        """Run the full fetch/merge/split/sort pipeline for [last_tick, end_time].

        Returns:
            Tuple of (completed_events, current_event) as described in
            fetch_and_prepare_events().
        """
        window_id = self.event_fetcher.bucket_by_client["aw-watcher-window"][0]

        # Live sync takes answers from answers_before(), once last_tick is past
        # them: they come after the time they cover, and what has been recorded
        # since then cannot be seen from the events after last_tick.
        self._ask_away_events = (
            [] if self.is_live else self._fetch_answers(self.last_tick, self.end_time)
        )
        if self._ask_away_events:
            logger.info(f"Fetched {len(self._ask_away_events)} ask-away events")
        merged_afk_events = self._prepare_status_events(
            self.last_tick, self.end_time, self._ask_away_events
        )

        # Fetch window events and merge with AFK events
        window_events = self.event_fetcher.get_events(
            window_id, start=self.last_tick, end=self.end_time
        )

        # Check for missing or stale window events (only in live monitoring mode)
        if not self.end_time:
            self._check_stale_window_events(window_events, merged_afk_events)

        afk_window_events = window_events + merged_afk_events

        # Sort by timestamp
        afk_window_events.sort(key=lambda e: normalize_timestamp(e["timestamp"]))

        # Split window events that overlap with AFK periods
        afk_window_events = self._split_window_events_by_afk(afk_window_events, merged_afk_events)

        # Filter out events that end before or at last_tick
        if self.last_tick:
            afk_window_events = [
                e for e in afk_window_events if get_event_range(e)[1] > self.last_tick
            ]

        if len(afk_window_events) == 0:
            return [], None

        # Historical mode vs live monitoring
        if self.end_time:
            return afk_window_events, None
        else:
            current_event = afk_window_events[-1] if len(afk_window_events) > 0 else None
            completed_events = afk_window_events[:-1] if len(afk_window_events) > 1 else []
            return completed_events, current_event

    def _fetch_answers(self, start: datetime | None, end: datetime | None) -> list[dict]:
        """The afk-prompt answers overlapping [start, end]."""
        bucket = self.event_fetcher.get_ask_away_bucket()
        return self.event_fetcher.get_events(bucket, start=start, end=end) if bucket else []

    def answers_before(self, end: datetime) -> list[dict]:
        """The afk-prompt answers to periods in the day before end, in order."""
        return sorted(
            (
                answer
                # Not up to end: the server would clip an answer reaching past it
                for answer in self._fetch_answers(end - LATE_ANSWER_REACH, None)
                if get_event_range(answer)[1] <= end
            ),
            key=get_event_range,
        )

    def answered_afk_periods(self, answers: list[dict]) -> list[tuple[datetime, datetime]]:
        """The AFK periods in the time answers cover, by the same rules as in a batch run."""
        ranges = [get_event_range(answer) for answer in answers]
        # Look a bit wider: aw-server clips events to the range, and an AFK
        # period cut down to a short answer would be too short to count.
        margin = timedelta(seconds=2 * self.pipeline_config.max_mixed_interval)
        events = self._prepare_status_events(
            min(start for start, _ in ranges) - margin,
            max(end for _, end in ranges) + margin,
            answers,
            use_cache=False,
        )
        return [get_event_range(e) for e in events if e["data"].get("status") == "afk"]

    def _prepare_status_events(
        self,
        start: datetime | None,
        end: datetime | None,
        answers: list[dict],
        use_cache: bool = True,
    ) -> list[dict]:
        """Fetch AFK and lid events, and merge them into one list of status events.

        Args:
            start: Start of the range to fetch
            end: End of the range to fetch
            answers: afk-prompt answers to take as evidence of AFK
            use_cache: False for a range the event cache may not cover
        """
        afk_id = self.event_fetcher.bucket_by_client["aw-watcher-afk"][0]

        # Fetch AFK events
        afk_events = self.event_fetcher.get_events(
            afk_id, start=start, end=end, use_cache=use_cache
        )

        # Apply workaround if enabled
        if self.pipeline_config.enable_afk_gap_workaround:
            afk_events = self._apply_afk_gap_workaround(afk_events)

        # Merge consecutive AFK events with the same status
        # This combines many short heartbeat events into longer events
        # so they pass the duration filter below
        afk_events = self._merge_consecutive_afk_events(afk_events)

        # Time with keyboard input is no answer's to take, also where it is
        # too short for the filter below but long enough to be recorded.
        at_keyboard = [
            get_event_range(x)
            for x in afk_events
            if x["data"].get("status") == "not-afk"
            and x["duration"] >= timedelta(seconds=self.pipeline_config.min_recording_interval)
        ]

        # Filter out short AFK events
        afk_events = [
            x
            for x in afk_events
            if x["duration"] > timedelta(seconds=self.pipeline_config.max_mixed_interval)
        ]

        # Fetch lid events if available and enabled
        lid_events = []
        if self.pipeline_config.enable_lid_events:
            lid_bucket = self.event_fetcher.get_lid_bucket()
            if lid_bucket:
                lid_events = self.event_fetcher.get_events(
                    lid_bucket, start=start, end=end, use_cache=use_cache
                )

                # Filter out short lid cycles (except boot gaps)
                lid_events = [
                    e
                    for e in lid_events
                    if e["duration"] > timedelta(seconds=self.pipeline_config.min_lid_duration)
                    or e["data"].get("boot_gap", False)
                ]

                if lid_events:
                    logger.info(f"Fetched {len(lid_events)} lid events (after filtering)")

        # Merge lid events with AFK events
        merged_afk_events = self._merge_afk_and_lid_events(afk_events, lid_events)

        # Extend AFK events back to ask-away start before the caller builds the
        # combined stream, so that (a) window heartbeats during the idle-timeout
        # countdown are removed correctly by the split there, and (b) the AFK
        # events re-added to the stream by that same split already reflect the
        # extended span. Extending only *after* building afk_window_events
        # would split window events against the extended boundary but re-add
        # the original (shorter) AFK events, leaving the countdown gap
        # uncovered by any event.
        merged_afk_events = self._extend_afk_events_to_ask_away_start(
            merged_afk_events, answers, at_keyboard
        )
        return self._add_answered_afk(merged_afk_events, answers, at_keyboard)

    def get_ask_away_events(self) -> list:
        """Get the ask-away events fetched during the last pipeline run."""
        return self._ask_away_events

    def _check_stale_window_events(self, window_events: list, afk_events: list) -> None:
        """Check if window events are missing or stale, and warn the user.

        This helps diagnose issues where aw-watcher-window is not running.
        Skipped while the user is AFK: the window watcher rightly reports
        nothing then, so the warning would be a false alarm.  The latest AFK
        status only counts while it is current; one that ended longer ago
        than the stale threshold may come from an AFK watcher that stopped
        along with the window watcher.

        Args:
            window_events: List of window events fetched from ActivityWatch
            afk_events: AFK/not-afk status events (AFK and lid watchers
                merged), as filtered by max_mixed_interval and
                min_lid_duration: the first minutes of an absence may not
                show up yet, so one warning can still slip through then.
        """
        now = datetime.now(UTC)

        if afk_events:
            latest = max(afk_events, key=lambda e: get_event_range(e)[1])
            if (
                latest["data"].get("status") == "afk"
                and now - get_event_range(latest)[1] < DEFAULT_STALE_EVENTS_THRESHOLD
            ):
                return

        # Don't warn too frequently
        if (
            self._last_stale_warning
            and (now - self._last_stale_warning) < self._stale_warning_interval
        ):
            return

        if not window_events:
            # No window events at all
            logger.error(
                "No window events found. Is aw-watcher-window running? "
                "Check: systemctl --user status aw-watcher-window"
            )
            user_output(
                "ERROR: No window events found. Is aw-watcher-window running?",
                color="red",
                attrs=["bold"],
            )
            self._last_stale_warning = now
            return

        # Find the most recent window event
        most_recent = max(
            window_events,
            key=lambda e: normalize_timestamp(e["timestamp"]) + normalize_duration(e["duration"]),
        )
        most_recent_end = normalize_timestamp(most_recent["timestamp"]) + normalize_duration(
            most_recent["duration"]
        )

        staleness = now - most_recent_end
        if staleness > DEFAULT_STALE_EVENTS_THRESHOLD:
            minutes_stale = staleness.total_seconds() / 60
            logger.error(
                f"Window events are stale (last event ended {minutes_stale:.1f} minutes ago). "
                "Is aw-watcher-window running?"
            )
            user_output(
                f"ERROR: Window events are stale (last event {minutes_stale:.1f} min ago). "
                "Is aw-watcher-window running?",
                color="red",
                attrs=["bold"],
            )
            self._last_stale_warning = now

    def _apply_afk_gap_workaround(self, afk_events: list) -> list:
        """Apply workaround for aw-watcher-window-wayland issue #41.

        Issue: https://github.com/ActivityWatch/aw-watcher-window-wayland/issues/41
        Problem: AFK watcher on Wayland may not report AFK events, leaving gaps
                 between "not-afk" events that should be treated as AFK periods.

        Args:
            afk_events: List of AFK events from ActivityWatch

        Returns:
            Modified list of AFK events with synthetic gaps filled in
        """
        if len(afk_events) <= 1:
            return afk_events

        # Sort events by timestamp to find gaps
        sorted_events = sorted(afk_events, key=lambda x: x["timestamp"])

        # Find gaps between consecutive events and fill with synthetic AFK events.
        # Track the max end seen so far (not just the previous event's end) since
        # events are sorted by start only - a short event nested inside a longer
        # one would otherwise manufacture a false gap from its own (earlier) end.
        synthetic_afk_events = []
        max_end_so_far = sorted_events[0]["timestamp"] + sorted_events[0]["duration"]
        for i in range(1, len(sorted_events)):
            curr_event = sorted_events[i]

            # Calculate gap between the max end seen so far and start of current
            gap_start = max_end_so_far
            gap_end = curr_event["timestamp"]
            gap_duration = gap_end - gap_start

            # Only create synthetic AFK event if gap is significant
            if gap_duration.total_seconds() >= self.pipeline_config.min_recording_interval:
                synthetic_afk_events.append(
                    {"data": {"status": "afk"}, "timestamp": gap_start, "duration": gap_duration}
                )

            max_end_so_far = max(max_end_so_far, curr_event["timestamp"] + curr_event["duration"])

        # Combine original and synthetic events
        return afk_events + synthetic_afk_events

    @staticmethod
    def _merge_consecutive_afk_events(afk_events: list) -> list:
        """Merge consecutive AFK events with the same status into single events.

        The AFK watcher sends heartbeat events that can result in many short
        events with the same status. This merges them so that long continuous
        AFK periods are represented as single events (which pass the filter).

        Args:
            afk_events: List of AFK events

        Returns:
            List of merged AFK events
        """
        if len(afk_events) <= 1:
            return afk_events

        # Sort by timestamp
        sorted_events = sorted(afk_events, key=lambda x: normalize_timestamp(x["timestamp"]))

        merged = []
        current = None

        for event in sorted_events:
            event_start = normalize_timestamp(event["timestamp"])
            event_end = event_start + normalize_duration(event["duration"])
            event_status = event["data"].get("status")

            if current is None:
                current = {
                    "timestamp": event["timestamp"],
                    "duration": event["duration"],
                    "data": event["data"].copy(),
                    "_end": event_end,
                }
                continue

            current_end = current["_end"]
            current_status = current["data"].get("status")

            # Check if this event is consecutive (within 5 minutes) and same status
            gap = (event_start - current_end).total_seconds()
            if gap <= 300 and event_status == current_status:
                # Extend current event - use max() since events are sorted by
                # start only, so a same-status event nested inside a longer one
                # (event_end < current_end) must not rewind the merged end.
                current["_end"] = max(current_end, event_end)
                current["duration"] = current["_end"] - normalize_timestamp(current["timestamp"])
            else:
                # Start new event
                del current["_end"]
                merged.append(current)
                current = {
                    "timestamp": event["timestamp"],
                    "duration": event["duration"],
                    "data": event["data"].copy(),
                    "_end": event_end,
                }

        # Don't forget the last event
        if current:
            del current["_end"]
            merged.append(current)

        return merged

    def _merge_afk_and_lid_events(self, afk_events: list, lid_events: list) -> list:
        """Merge lid events with AFK events, giving lid events priority.

        Strategy:
        - Lid closed -> ALWAYS system-afk (overrides user activity detection)
        - Lid open during AFK -> keep AFK state from aw-watcher-afk
        - Lid events are converted to AFK-compatible format

        Args:
            afk_events: Events from aw-watcher-afk
            lid_events: Events from aw-watcher-lid

        Returns:
            Merged list of AFK events (lid events converted to AFK format)
        """
        if not lid_events:
            return afk_events

        # Convert lid events to AFK-compatible format
        converted_lid_events = []
        for event in lid_events:
            data = event["data"]

            # Determine AFK status based on lid/suspend/lock/boot state
            if (
                data.get("lid_state") == "closed"
                or data.get("suspend_state") == "suspended"
                or data.get("lock_state") == "locked"
                or data.get("boot_gap", False)
            ):
                status = "afk"
            else:
                status = "not-afk"

            converted_event = {
                "timestamp": event["timestamp"],
                "duration": event["duration"],
                "data": {
                    "status": status,
                    "source": "lid",
                    "original_data": data,
                },
            }

            # Boot-gap events are "unknown" placeholders: the LID watcher sets
            # their duration to (current_time - last_seen), which heartbeats keep
            # extending all day.  Once the AFK watcher has real data the boot-gap
            # is over, so clip it to end at the first AFK watcher event that starts
            # within the boot-gap window.  This prevents a bedtime boot-gap from
            # swallowing an entire following day of activity.
            if data.get("boot_gap", False):
                boot_start = normalize_timestamp(converted_event["timestamp"])
                boot_end = boot_start + normalize_duration(converted_event["duration"])
                first_afk_start = min(
                    (
                        normalize_timestamp(e["timestamp"])
                        for e in afk_events
                        if normalize_timestamp(e["timestamp"]) > boot_start
                        and normalize_timestamp(e["timestamp"]) < boot_end
                    ),
                    default=None,
                )
                if first_afk_start is not None:
                    converted_event = {
                        **converted_event,
                        "duration": first_afk_start - boot_start,
                    }

            converted_lid_events.append(converted_event)

        # Resolve conflicts: lid events override conflicting AFK events
        resolved_afk_events = self._resolve_event_conflicts(afk_events, converted_lid_events)

        # Merge and sort
        merged = resolved_afk_events + converted_lid_events
        merged.sort(key=lambda e: normalize_timestamp(e["timestamp"]))

        return merged

    def _resolve_event_conflicts(self, afk_events: list, priority_events: list) -> list:
        """Remove or trim AFK events that conflict with higher-priority lid events.

        Only removes/trims AFK events when the lid event indicates AFK (closed/suspended/locked)
        and the AFK event indicates activity (not-afk).

        Args:
            afk_events: Events from aw-watcher-afk
            priority_events: Events from lid watcher (in AFK format)

        Returns:
            List of AFK events with conflicts resolved
        """
        if not priority_events:
            return afk_events

        def events_overlap(
            e1_start: datetime, e1_end: datetime, e2_start: datetime, e2_end: datetime
        ) -> bool:
            """Check if two time ranges overlap."""
            return e1_start < e2_end and e2_start < e1_end

        def events_conflict(afk_event: dict, priority_event: dict) -> bool:
            """Check if two events conflict (overlap and different status).

            Only consider it a conflict when:
            1. They have different status, AND
            2. The priority event indicates AFK (lid closed/suspended/screen locked)
            """
            afk_status = afk_event["data"]["status"]
            priority_status = priority_event["data"]["status"]

            # Only conflict if priority event indicates AFK
            if priority_status != "afk":
                return False

            return afk_status != priority_status

        result = []
        for afk_event in afk_events:
            afk_start = normalize_timestamp(afk_event["timestamp"])
            afk_end = afk_start + normalize_duration(afk_event["duration"])

            conflicting = False
            for priority_event in priority_events:
                priority_start = normalize_timestamp(priority_event["timestamp"])
                priority_end = priority_start + normalize_duration(priority_event["duration"])

                if events_overlap(
                    afk_start, afk_end, priority_start, priority_end
                ) and events_conflict(afk_event, priority_event):
                    conflicting = True
                    break

            if not conflicting:
                result.append(afk_event)

        return result

    def _extend_afk_events_to_ask_away_start(
        self,
        afk_events: list[dict],
        ask_away_events: list[dict],
        at_keyboard: list[tuple[datetime, datetime]],
    ) -> list[dict]:
        """Extend AFK events backwards to the start of the matching ask-away event.

        During the idle-timeout countdown (~2 min) the window watcher keeps
        sending heartbeats while the user is already effectively AFK.  The AFK
        bucket event only starts when the idle protocol fires, but ask-away
        records the gap from the last not-afk heartbeat — i.e. 2 minutes
        earlier.

        By extending each AFK event back to the corresponding ask-away start,
        ``_split_window_events_by_afk`` will naturally remove the window events
        that fell in the countdown window, giving ask-away events correct
        precedence.

        Only "afk"-status events are extended; "not-afk" events are untouched.
        An AFK event is matched to an ask-away event when the ask-away start is
        strictly before the AFK event start AND the two intervals overlap.
        It is extended no further back than to the last keyboard input: an
        answer may start with an earlier absence, too short to count as AFK.
        """
        if not ask_away_events:
            return afk_events

        result = list(afk_events)
        for ask_event in ask_away_events:
            ask_start = normalize_timestamp(ask_event["timestamp"])
            ask_end = ask_start + normalize_duration(ask_event["duration"])

            # An answer starting inside an AFK period belongs to that period,
            # not to the countdown of a later one it reaches a few seconds into.
            if any(
                afk["data"].get("status") == "afk"
                and normalize_timestamp(afk["timestamp"])
                <= ask_start
                < normalize_timestamp(afk["timestamp"]) + normalize_duration(afk["duration"])
                for afk in afk_events
            ):
                continue

            for i, afk_event in enumerate(result):
                if afk_event["data"].get("status") != "afk":
                    continue

                afk_start = normalize_timestamp(afk_event["timestamp"])
                afk_end = afk_start + normalize_duration(afk_event["duration"])

                # ask-away must start before the AFK event AND actually overlap
                # with it (ask_end > afk_start, standard half-open interval
                # overlap).  Without the third condition a far-future AFK event
                # satisfies ask_start < afk_start trivially and gets extended
                # backwards by hours, swallowing all window events in between.
                if ask_start < afk_start and afk_end > ask_start and ask_end > afk_start:
                    new_start = max(
                        [ask_start] + [min(e, afk_start) for s, e in at_keyboard if s < afk_start]
                    )
                    new_duration = afk_end - new_start
                    result[i] = {**afk_event, "timestamp": new_start, "duration": new_duration}
                    logger.debug(
                        f"Extended AFK event from {afk_start} back to {new_start} "
                        f"(ask-away: {ask_start}–{ask_end})"
                    )
                    break  # one ask-away event matches at most one AFK event

        return result

    def _add_answered_afk(
        self,
        status_events: list[dict],
        answers: list[dict],
        at_keyboard: list[tuple[datetime, datetime]],
    ) -> list[dict]:
        """Add AFK periods where an answer is the only evidence of one.

        An afk-prompt answer says the user was away, also when no watcher
        noticed: the AFK watcher records nothing while the computer is
        suspended, and the lid watcher may take the lid for open.  Keyboard
        input of min_recording_interval or more (at_keyboard, from the AFK
        watcher) still wins over an answer; shorter input, an open
        lid and windows do not.  Like for any other AFK period, up to
        max_mixed_interval is not worth an interval.
        """
        settled = at_keyboard + [
            get_event_range(e) for e in status_events if e["data"].get("status") == "afk"
        ]
        # Answers may touch (a split) or overlap; count each moment once.
        away: list[tuple[datetime, datetime]] = []
        for answer in sorted(answers, key=get_event_range):
            if not answer["data"].get("message"):
                continue
            start, end = get_event_range(answer)
            if away and start <= away[-1][1]:
                away[-1] = (away[-1][0], max(away[-1][1], end))
            else:
                away.append((start, end))
        added = [
            part
            for start, end in away
            for part in subtract_ranges(start, end, settled)
            if part[1] - part[0] > timedelta(seconds=self.pipeline_config.max_mixed_interval)
        ]
        if not added:
            return status_events

        result = []
        for event in status_events:
            if event["data"].get("status") == "afk":
                result.append(event)
                continue
            # An open lid would end the added AFK period at its own start.
            result += [
                {**event, "timestamp": start, "duration": end - start}
                for start, end in subtract_ranges(*get_event_range(event), added)
            ]
        result += [
            {"data": {"status": "afk"}, "timestamp": start, "duration": end - start}
            for start, end in added
        ]
        result.sort(key=lambda e: normalize_timestamp(e["timestamp"]))
        return result

    def _split_window_events_by_afk(self, events: list[dict], afk_events: list[dict]) -> list[dict]:
        """Split window events when they overlap with AFK periods.

        When a window event spans across an AFK period, split it into:
        1. Part before AFK (original tags)
        2. AFK period (afk tag)
        3. Part after AFK (original tags)

        Args:
            events: Combined list of window and AFK events
            afk_events: List of AFK events to check for overlaps

        Returns:
            List of events with window events split at AFK boundaries
        """
        if not afk_events:
            return events

        # Separate window and AFK events
        window_events = [e for e in events if "status" not in e["data"]]
        status_events = [e for e in events if "status" in e["data"]]

        # Pre-normalize and sort AFK ("afk"-status only) events once, instead
        # of re-parsing every AFK timestamp for every window event (O(W*A)
        # re-parsing). window_events is already sorted by start (it's a
        # filtered subset of the caller's sorted combined list); sorting
        # afk_windows here too lets the loop below sweep both lists forward
        # with a single pointer instead of rescanning from the start each time.
        afk_windows = sorted(
            (get_event_range(afk) for afk in afk_events if afk["data"].get("status") == "afk"),
            key=lambda pair: pair[0],
        )

        result = []
        low = 0  # first afk_windows index that might still overlap a future window

        for window_event in window_events:
            window_start, window_end = get_event_range(window_event)

            # Drop AFK periods that ended before this window starts: since
            # window starts are non-decreasing, they can't overlap this or
            # any later window either.
            while low < len(afk_windows) and afk_windows[low][1] <= window_start:
                low += 1

            # Collect AFK periods overlapping this window, without advancing
            # `low` past ones that may still overlap a later window (e.g. one
            # long AFK period spanning several short window events).
            overlapping_afk = []
            i = low
            while i < len(afk_windows) and afk_windows[i][0] < window_end:
                if afk_windows[i][1] > window_start:
                    overlapping_afk.append(afk_windows[i])
                i += 1

            if not overlapping_afk:
                result.append(window_event)
                continue

            # Split window event at AFK boundaries (overlapping_afk is
            # already sorted, since afk_windows is and this is a subsequence)
            current_time = window_start
            for afk_start, afk_end in overlapping_afk:
                # Add window portion before AFK (if any)
                if current_time < afk_start < window_end:
                    duration_td = afk_start - current_time
                    result.append(
                        {
                            **window_event,
                            "timestamp": current_time,
                            "duration": duration_td,
                        }
                    )

                # Move current_time to after this AFK period
                current_time = max(current_time, afk_end)

            # Add remaining window portion after all AFK periods
            if current_time < window_end:
                duration_td = window_end - current_time
                result.append(
                    {
                        **window_event,
                        "timestamp": current_time,
                        "duration": duration_td,
                    }
                )

        # Add all status events back and re-sort
        result.extend(status_events)
        result.sort(key=lambda x: normalize_timestamp(x["timestamp"]))

        return result
