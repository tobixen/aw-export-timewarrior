import logging
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from pathlib import Path
from time import sleep

from .aw_client import FALLBACK_TO_RECENT_LOOKBACK, EventFetcher
from .config import config
from .event_pipeline import EventPipeline, EventPipelineConfig, overlapping_event_bounds
from .output import user_output
from .state import AfkState, StateManager
from .tag_extractor import (
    EMACS_CANDIDATE_REACH,
    EMACS_LOOKAHEAD_BUFFER_SECONDS,
    ExclusiveGroupError,
    TagExtractor,
)
from .time_tracker import ProtectedIntervalError
from .timew_tracker import TimewTracker
from .utils import (
    get_event_range,
    parse_datetime,
    strip_timew_hints,
    subtract_ranges,
    ts2strtime,
)

# Configure structured logging
logger = logging.getLogger(__name__)

# Magic number constants with explanations
# Minimum ratio of known events to total tracked time.
# If less than this ratio is accounted for, tag the interval as UNKNOWN.
# For example, 0.2 means at least 20% of tracked time should be known events.
MIN_KNOWN_ACTIVITY_RATIO = 0.2

# The shortest stretch after a split answer that is exported as unanswered
# AFK time rather than left to the answer (absorbs rounding in the dialog).
UNANSWERED_REST_MIN = timedelta(minutes=1)

# Debug threshold: trigger breakpoint if skipping an event longer than this duration.
# This helps catch unexpected behavior where significant events are being skipped.
DEBUG_SKIP_THRESHOLD_SECONDS = 30

# Buffers extending the ActivityWatch event cache range beyond the requested
# tracking window.  A cached bucket serves every get_corresponding_event
# lookup from one fetch, so anything the cache range excludes is invisible to
# those lookups -- the range has to cover the widest search they perform in
# either direction: fallback_to_recent's lookback, the per-app lookahead
# override (currently emacs's) and the bracketing search's reach.
_WIDEST_SUBEVENT_SEARCH = max(
    FALLBACK_TO_RECENT_LOOKBACK,
    timedelta(seconds=EMACS_LOOKAHEAD_BUFFER_SECONDS),
    EMACS_CANDIDATE_REACH,
)
CACHE_LOOKBACK_BUFFER = _WIDEST_SUBEVENT_SEARCH + timedelta(minutes=1)  # + margin
CACHE_LOOKAHEAD_MARGIN = _WIDEST_SUBEVENT_SEARCH + timedelta(minutes=1)  # + margin


def _answer_key(answer: dict) -> int | datetime:
    """What identifies an afk-prompt answer: its id, for lack of one its start.

    The start changes from query to query when aw-server clips the event.
    """
    event_id = answer.get("id")
    return answer["timestamp"] if event_id is None else event_id


def parse_message_tags(message: str) -> set[str]:
    """Parse a message string into tags, respecting quoted strings.

    Space-delimited words become separate tags, but quoted strings
    are treated as single tags. Preserves original casing.

    Examples:
        "food 4FAMILY" -> {"food", "4FAMILY"}
        '"my project" coding' -> {"my project", "coding"}
        "4BREAK 'long tag'" -> {"4BREAK", "long tag"}

    Args:
        message: The message string to parse

    Returns:
        Set of tags extracted from the message
    """
    try:
        # shlex.split handles both single and double quotes
        words = shlex.split(message.strip())
        return {word for word in words if word}
    except ValueError:
        # If shlex fails (unmatched quotes), fall back to simple split
        return {word for word in message.strip().split() if word}


class EventMatchResult(Enum):
    """Result of matching an event to tags."""

    IGNORED = auto()  # Event too short to process
    NO_MATCH = auto()  # Event processed but no tags found
    # Browser/editor sub-event found but no rule of that type matched.  A tmux
    # sub-event that matched no rule falls through to the app rules instead and
    # lands in NO_MATCH when those miss too (see TagExtractor.get_tmux_tags).
    UNHANDLED = auto()
    MATCHED = auto()  # Tags found


@dataclass
class TagResult:
    """Result of tag extraction from an event.

    Attributes:
        result: The match result (IGNORED, NO_MATCH, or MATCHED)
        tags: Set of extracted tags (empty if no match)
        reason: Optional explanation (useful for debugging/logging)
    """

    result: EventMatchResult
    tags: set[str] = field(default_factory=set)
    reason: str = ""

    def __bool__(self) -> bool:
        """Allow boolean checks: if tag_result: ..."""
        return self.result == EventMatchResult.MATCHED


def get_tuning_param(config: dict, param_name: str, env_var: str, default: float) -> float:
    """Get a tuning parameter from config or environment variable.

    Priority order (highest to lowest):
    1. Environment variable (allows temporary override)
    2. config['tuning'][param_name] (persistent configuration)
    3. default value

    This allows users to temporarily override via env vars (e.g., for testing)
    while having persistent defaults in config.

    Args:
        config: Configuration dictionary
        param_name: Name in config['tuning'] section
        env_var: Environment variable name (e.g., 'AW2TW_SLEEP_INTERVAL')
        default: Default value if neither config nor env var is set

    Returns:
        The parameter value as float
    """
    # Environment variable takes highest priority for temporary overrides
    env_value = os.environ.get(env_var)
    if env_value:
        return float(env_value)

    # Then check config file
    if "tuning" in config and param_name in config["tuning"]:
        return float(config["tuning"][param_name])

    # Fall back to default
    return default


# Special tags that have specific meanings
SPECIAL_TAGS = {"manual", "override", "not-afk"}


def load_config(config_path: str | Path | None) -> dict:
    # Load custom config if provided
    from . import config as config_module

    if config_path:
        config_module.load_custom_config(config_path)
    return config_module.config


## We keep quite some statistics here, all the counters should be documented
## TODO: Resetting counters should be done through explicit methods in this class and
## not through arbitrary assignments in unrelated methods
@dataclass
class Exporter:
    ## State Manager - centralized state management
    _state: StateManager = field(default_factory=StateManager, init=False, repr=False)

    ## Information from timew about the current tagging (not part of StateManager)
    timew_info: dict | None = None

    ## Testing and debugging options
    dry_run: bool = False  # If True, don't actually modify timewarrior
    verbose: bool = False  # If True, show detailed reasoning
    show_diff: bool = False  # If True, show diffs in dry-run mode
    show_fix_commands: bool = False  # If True, show timew track commands to fix differences
    apply_fix: bool = False  # If True, execute timew track commands to fix differences
    # How many fix commands failed under apply_fix.  `diff --apply` exits
    # non-zero on it: a failure that is only printed is invisible to a caller.
    failed_fix_commands: int = field(default=0, init=False)
    hide_diff_report: bool = False  # If True, hide the detailed comparison report
    hide_processing_output: bool = False  # If True, hide "would execute" messages
    show_unmatched: bool = False  # If True, show events that didn't match any rules
    show_timeline: bool = False  # If True, show side-by-side timeline view in diff mode
    enable_pdb: bool = False  # If True, drop into debugger on unexpected states
    enable_assert: bool = True  # If True, assert on unexpected states
    config: dict | None = None  # Configuration
    config_path: str | Path | None = None  # Configuration file name
    test_data: dict | None = None  # Optional test data instead of querying AW
    start_time: datetime | None = None  # Optional start time for processing window
    end_time: datetime | None = None  # Optional end time for processing window
    # Widen start_time/end_time to the whole afk-status (afk and not-afk) and
    # afk-prompt events crossing them
    whole_edge_events: bool = False
    captured_commands: list | None = (
        None  # Captures timew commands when set to a list (for testing)
    )
    unmatched_events: list = field(
        default_factory=list
    )  # Tracks events that didn't match any rules
    _ask_away_messages: dict = field(
        default_factory=dict, init=False, repr=False
    )  # Maps (timestamp, duration) to ask-away messages
    # Whether the interval being tracked was forced on the accumulator (see
    # ensure_tag_exported), and the tags of the last export.
    _current_interval_forced: bool = field(default=True, init=False, repr=False)
    _last_exported_tags: set = field(default_factory=set, init=False, repr=False)
    _exported_answers: set = field(
        default_factory=set, init=False, repr=False
    )  # _answer_key() of ask-away events already exported (prevents duplicate exports)
    # Whether answers given before live sync started have been noted as done
    _old_answers_noted: bool = field(default=False, init=False, repr=False)
    _retagged_interval: tuple[str, frozenset[str]] | None = field(
        default=None, init=False, repr=False
    )  # (start, tags) of the open interval right after retag rules last ran

    # Short event accumulation tracking - prevents ignoring rapid activity in same app/rule
    # Example: flipping through photos in feh creates many <3s events, but total time is significant
    _short_event_context: tuple | None = field(
        default=None, init=False, repr=False
    )  # (app, frozenset(tags) or None)
    _short_event_first_time: datetime | None = field(
        default=None, init=False, repr=False
    )  # Timestamp of first short event in current sequence
    _short_event_accumulated: timedelta = field(
        default_factory=timedelta, init=False, repr=False
    )  # Accumulated duration of short events in current sequence

    def __post_init__(self):
        if not self.config:
            self.config = load_config(self.config_path)
        # Convert terminal_apps list to lowercase set for efficient lookups
        self.terminal_apps = {app.lower() for app in self.config.get("terminal_apps", [])}

        # When using test data, automatically set start_time and end_time from metadata if not already set
        if self.test_data:
            metadata = self.test_data.get("metadata", {})
            # Use parse_datetime (not bare fromisoformat): it normalizes a
            # tz-less metadata timestamp to an aware datetime (local tz),
            # matching the CLI path. A naive end_time would later TypeError
            # against datetime.now(UTC) in EventPipeline.fetch_and_prepare_events.
            if not self.start_time and "start_time" in metadata:
                self.start_time = parse_datetime(metadata["start_time"])
            if not self.end_time and "end_time" in metadata:
                self.end_time = parse_datetime(metadata["end_time"])

        ## Initialize EventFetcher for all ActivityWatch data access
        client_name = "timewarrior_test_export" if self.dry_run else "timewarrior_export"
        # Enable event caching for batch/historical processing. This avoids
        # repeated HTTP requests to ActivityWatch for the same data, reducing
        # get_events() calls from O(N events) to O(number of buckets). Extend
        # the cache range by a small buffer to catch events that start just
        # before start_time (e.g. browser events from get_corresponding_event
        # lookback).
        #
        # The cache is only sound when the range is genuinely closed: start and
        # end set AND end already in the past. A future end_time (bounded live
        # sync `sync --from <past> --to <future>`) is still an open range - new
        # heartbeats keep arriving - so caching the first snapshot would freeze
        # the live portion. This mirrors EventPipeline's batch-memo gate
        # (end_time <= now); "start and end both set" (batch_mode) is *not* the
        # right discriminator, as it also matches the future case.
        self.event_fetcher = EventFetcher(
            test_data=self.test_data,
            client_name=client_name,
            log_callback=self.log,
        )
        if self.whole_edge_events and self.batch_mode:
            start, end = overlapping_event_bounds(
                self.event_fetcher, self.start_time, self.end_time
            )
            if (start, end) != (self.start_time, self.end_time):
                print(
                    f"Widened time range to {start.astimezone()} to {end.astimezone()} "
                    "to take in whole events crossing its edges",
                    file=sys.stderr,
                )
                self.start_time, self.end_time = start, end
        if (
            self.batch_mode
            and not self.test_data
            and self.end_time is not None
            and self.end_time <= datetime.now(UTC)
        ):
            self.event_fetcher.reset_cache(
                (
                    self.start_time - CACHE_LOOKBACK_BUFFER,
                    self.end_time + CACHE_LOOKAHEAD_MARGIN,
                )
            )

        # Initialize TagExtractor for all tag matching logic
        # Pass lambda to support tests that change config after initialization
        # In dry_run mode, use default_retry=0 to avoid sleeping on recent events
        self.tag_extractor = TagExtractor(
            config=lambda: self.config,
            event_fetcher=self.event_fetcher,
            terminal_apps=self.terminal_apps,
            log_callback=self.log,
            default_retry=0 if self.dry_run else 6,
        )

        # Initialize TimeTracker for time tracking backend
        # Use DryRunTracker in dry-run mode to prevent actual command execution
        # DryRunTracker will still capture commands for testing
        if self.dry_run:
            from .time_tracker import DryRunTracker

            # Initialize captured_commands list for dry-run mode if not already set
            if self.captured_commands is None:
                self.captured_commands = []

            self.tracker = DryRunTracker(
                capture_commands=self.captured_commands, hide_output=self.hide_processing_output
            )
        else:
            # Pass captured_commands (None in normal operation, list in tests)
            # When None, timew output goes to terminal; when list, output is captured
            self.tracker = TimewTracker(
                grace_time=None,
                capture_commands=self.captured_commands,
                hide_output=self.hide_processing_output,
            )

        # Initialize tuning parameters from config (with env var override support)
        self.aw_warn_threshold = get_tuning_param(
            self.config, "aw_warn_threshold", "AW2TW_AW_WARN_THRESHOLD", 300.0
        )
        self.sleep_interval = get_tuning_param(
            self.config, "sleep_interval", "AW2TW_SLEEP_INTERVAL", 30.0
        )
        self.ignore_interval = get_tuning_param(
            self.config, "ignore_interval", "AW2TW_IGNORE_INTERVAL", 3.0
        )
        self.min_recording_interval = get_tuning_param(
            self.config, "min_recording_interval", "AW2TW_MIN_RECORDING_INTERVAL", 90.0
        )
        self.min_tag_recording_interval = get_tuning_param(
            self.config, "min_tag_recording_interval", "AW2TW_MIN_TAG_RECORDING_INTERVAL", 50.0
        )
        self.stickyness_factor = get_tuning_param(
            self.config, "stickyness_factor", "AW2TW_STICKYNESS_FACTOR", 0.1
        )
        self.max_mixed_interval = get_tuning_param(
            self.config, "max_mixed_interval", "AW2TW_MAX_MIXED_INTERVAL", 240.0
        )

        # Derived values
        self.min_recording_interval_adj = self.min_recording_interval * (1 + self.stickyness_factor)
        self.min_tag_recording_interval_adj = self.min_tag_recording_interval * (
            1 + self.stickyness_factor
        )

        # Initialize event pipeline for fetching and preparing events
        pipeline_config = EventPipelineConfig.from_config(self.config)
        # Override with tuning values that were already extracted
        pipeline_config.min_recording_interval = self.min_recording_interval
        pipeline_config.max_mixed_interval = self.max_mixed_interval
        self._pipeline = EventPipeline(
            event_fetcher=self.event_fetcher,
            pipeline_config=pipeline_config,
            last_tick=self.state.last_tick,
            end_time=self.end_time,
            start_time=self.start_time,
        )

        # Only check bucket freshness when using real ActivityWatch data
        if not self.test_data:
            for bucketclient in ("aw-watcher-window", "aw-watcher-afk"):
                assert bucketclient in self.event_fetcher.bucket_by_client
            self.event_fetcher.check_bucket_freshness()

    ## TODO: perhaps better to have an _assert method
    def breakpoint(self, reason: str = "Unexpected condition"):
        self.log(f"ASSERTION FAILED: {reason}", level=logging.ERROR)
        if self.enable_pdb:
            breakpoint()
        elif self.enable_assert:
            raise AssertionError(reason)

    @property
    def batch_mode(self) -> bool:
        """True when processing an explicit historical range (start_time and
        end_time both set), as opposed to continuous/live sync mode."""
        return bool(self.start_time and self.end_time)

    def _log_in_batch_else_breakpoint(
        self, batch_message: str, sync_reason: str | None = None, event=None
    ) -> None:
        """Log an expected anomaly at DEBUG in batch mode, or breakpoint in sync mode.

        Several conditions are normal artifacts of processing historical data
        in batch/diff mode but indicate a real problem if seen in live sync
        mode. This centralizes that mode-dependent policy.

        Args:
            batch_message: Message to log at DEBUG when self.batch_mode is True
            sync_reason: Message passed to self.breakpoint() otherwise (uses
                breakpoint()'s own default reason if not given)
            event: Optional event to attach to the batch-mode log entry
        """
        if self.batch_mode:
            self.log(batch_message, event=event, level=logging.DEBUG)
        elif sync_reason is not None:
            self.breakpoint(sync_reason)
        else:
            self.breakpoint()

    def apply_retag_rules(self, source_tags: set[str]) -> set[str]:
        """Apply retag rules with proper error handling for exclusive group violations.

        Wraps TagExtractor.apply_retag_rules to handle ExclusiveGroupError
        and respect enable_pdb/enable_assert settings.

        Args:
            source_tags: Set of tags to transform

        Returns:
            Transformed set of tags, or original tags if violation occurs and pdb is enabled
        """
        try:
            return self.tag_extractor.apply_retag_rules(source_tags)
        except ExclusiveGroupError as e:
            self.log(str(e), level=logging.ERROR)
            if self.enable_pdb:
                # Make exception info available for debugging
                exc = e  # noqa: F841 - available in debugger
                breakpoint()
                # After debugging, return original tags to continue
                return source_tags
            elif self.enable_assert:
                raise
            else:
                # In normal mode, re-raise to stop execution
                raise

    @property
    def state(self) -> StateManager:
        """Access to the StateManager instance."""
        return self._state

    def load_test_data(self, file_path):
        """Load test data from a JSON/YAML file."""
        from .export import load_test_data as load_file

        self.test_data = load_file(file_path)
        # Reinitialize with test data
        self.__post_init__()

    def get_captured_commands(self) -> list:
        """
        Get the list of captured timew commands.

        Returns:
            List of command lists, e.g. [['timew', 'start', 'tag1', 'tag2', '2025-01-01T10:00:00'], ...]
        """
        return self.captured_commands if self.captured_commands is not None else []

    def clear_captured_commands(self) -> None:
        """Clear the captured commands list."""
        if self.captured_commands is not None:
            self.captured_commands.clear()

    def get_suggested_intervals(self):
        """
        Extract suggested intervals from captured timew commands.

        Returns:
            List of SuggestedInterval objects
        """
        from .compare import SuggestedInterval

        if self.captured_commands is None:
            return []

        intervals = []
        current_start = None
        current_tags = set()

        for cmd in self.captured_commands:
            if len(cmd) < 2:
                continue

            command = cmd[1]  # 'start', 'stop', etc.

            if command == "start":
                # Extract tags and timestamp
                # Format: ['timew', 'start', 'tag1', 'tag2', ..., '2025-01-01T10:00:00', ':adjust']
                # Drop timew hint tokens (leading ':', e.g. ':adjust' added by
                # TimewTracker.start_tracking) -- they are neither tags nor the
                # timestamp.
                parts = strip_timew_hints(cmd[2:])
                tags = set(parts[:-1])  # All elements between 'start' and timestamp
                timestamp_str = parts[-1]

                # Parse timestamp - timestamps in commands are normally local
                # (generated with since.astimezone().strftime()), but parse_datetime
                # also correctly honors an explicit 'Z'/offset if one is present,
                # rather than stripping it and misreading UTC as local.
                start = parse_datetime(timestamp_str).astimezone(UTC)

                # If there was a previous interval, close it
                if current_start:
                    intervals.append(
                        SuggestedInterval(start=current_start, end=start, tags=current_tags)
                    )

                # Start new interval
                current_start = start
                current_tags = tags

            elif command == "stop" and current_start:
                # Close current interval
                # May have timestamp as last arg
                if len(cmd) > 2 and cmd[-1].count("T") == 1:
                    end = parse_datetime(cmd[-1]).astimezone(UTC)
                else:
                    end = datetime.now(UTC)

                intervals.append(SuggestedInterval(start=current_start, end=end, tags=current_tags))

                current_start = None
                current_tags = set()

        # Close any open interval at end_time (fixes issue where final interval is lost)
        if current_start and self.end_time:
            end = self.end_time
            if end.tzinfo is None:
                end = end.astimezone(UTC)
            intervals.append(SuggestedInterval(start=current_start, end=end, tags=current_tags))

        return intervals

    def run_comparison(self) -> dict:
        """
        Run comparison between TimeWarrior database and ActivityWatch suggestions.

        Requires show_diff=True and will use start_time/end_time for the comparison window.

        Returns:
            Comparison dictionary with keys: 'matching', 'different_tags', 'missing', 'extra'
        """
        from .compare import (
            compare_intervals,
            fetch_timew_intervals,
            format_diff_output,
            format_timeline,
        )

        if not self.show_diff:
            return {}

        # Fetch what's in TimeWarrior
        timew_intervals = fetch_timew_intervals(self.start_time, self.end_time)

        # Get what we suggested
        suggested_intervals = self.get_suggested_intervals()

        # Compare
        comparison = compare_intervals(timew_intervals, suggested_intervals)

        # Display timeline view if requested
        if self.show_timeline:
            timeline_output = format_timeline(
                timew_intervals, suggested_intervals, self.start_time, self.end_time
            )
            print(timeline_output)

        # Display comparison report (unless hidden or showing timeline)
        if not self.hide_diff_report and not self.show_timeline:
            output = format_diff_output(comparison, verbose=self.verbose)
            print(output)

        # Generate and display/execute fix commands
        if self.show_fix_commands or self.apply_fix:
            self._handle_fix_commands(comparison)

        return comparison

    def _handle_fix_commands(self, comparison: dict) -> None:
        """Generate fix commands from a comparison and either display or apply them."""
        from .compare import generate_fix_commands

        fix_commands = generate_fix_commands(comparison)

        if not fix_commands:
            if self.hide_diff_report:
                print("No differences found - TimeWarrior matches ActivityWatch suggestions.")
            return

        if not self.apply_fix:
            print("\n" + "=" * 80)
            print("Commands to fix differences:")
            print("=" * 80 + "\n")
            for cmd in fix_commands:
                print(cmd)
            print("\n" + "=" * 80 + "\n")
            return

        print("\n" + "=" * 80)
        print("Applying fixes to TimeWarrior database...")
        print("=" * 80 + "\n")
        # Keep going past a failure: the remaining commands are independent,
        # and a half-applied diff is fixed by running it again.
        for cmd in fix_commands:
            if not self._apply_single_fix_command(cmd):
                self.failed_fix_commands += 1
        print("\n" + "=" * 80 + "\n")
        if self.failed_fix_commands:
            print(f"{self.failed_fix_commands} fix command(s) failed.", file=sys.stderr)

    def _apply_single_fix_command(self, cmd: str) -> bool:
        """Execute a single fix-command line, or skip it if blank/commented out.

        Returns False if the command failed; a skipped line is not a failure.
        """
        if not cmd.strip():
            return True
        if cmd.startswith("#"):
            print(f"Skipping (manual entry): {cmd}")
            return True

        print(f"Executing: {cmd}")
        # Remove comment part if present (e.g., "  # 2025-12-10 - old tags: ...")
        command_part = cmd.split("  #")[0].strip()
        try:
            # shlex.split (not str.split): generate_fix_commands quotes
            # multi-word tags (e.g. "personal communication") so they must
            # be un-quoted back into a single argument, not torn apart.
            result = subprocess.run(
                shlex.split(command_part),
                capture_output=True,
                text=True,
                check=True,
            )
            print("  ✓ Success")
            if result.stdout:
                print(f"    Output: {result.stdout.strip()}")
            return True
        except subprocess.CalledProcessError as e:
            print(f"  ✗ Failed (exit code {e.returncode})")
            if e.stderr:
                print(f"    stderr: {e.stderr.strip()}")
            if e.stdout:
                print(f"    stdout: {e.stdout.strip()}")
            print(f"    Command: {command_part}")
            return False

    def show_unmatched_events_report(self, limit: int = 10, verbose: bool = False) -> None:
        """Display a report of events that didn't match any rules.

        Args:
            limit: Maximum number of output lines to show (default: 10)
            verbose: If True, show additional context (URLs, paths, tmux info)
        """
        from .report import show_unmatched_events_report as _show_report

        _show_report(self.unmatched_events, limit=limit, verbose=verbose, exporter=self)

    def set_known_tick_stats(
        self,
        event: dict | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        manual: bool = False,
        tags: set[str] | str | None = None,
        reset_accumulator: bool = False,
        retain_accumulator: bool = True,
        record_export: bool = False,
        decision_timestamp: datetime | None = None,
        accumulator_before: dict | None = None,
    ) -> None:
        """
        Set statistics after exporting tags.

        Args:
            event: Event dictionary with timestamp and duration
            start: Start time (overrides event timestamp)
            end: End time (overrides event timestamp + duration)
            manual: Whether this is manual tracking
            tags: Tags being exported
            reset_accumulator: Whether to reset tag accumulator
            retain_accumulator: Whether to retain current tags with stickyness
            record_export: Whether to record this as an export for reporting
            decision_timestamp: When the export decision was triggered
            accumulator_before: Pre-stickyness accumulator state for accurate reporting
        """
        # Extract timestamps
        if event and not start:
            start = event["timestamp"]
        if event and not end:
            end = event["timestamp"] + event["duration"]
        if start and not end:
            end = start

        # Decision timestamp defaults to event timestamp if not provided
        if decision_timestamp is None and event:
            decision_timestamp = event["timestamp"]

        # Prepare tags for retention
        if tags is None:
            tags = set()
        elif isinstance(tags, str):
            tags = {tags}
        else:
            tags = set(tags)  # Ensure it's a set

        # Delegate to StateManager
        self.state.record_export(
            start=start,
            end=end,
            tags=tags,
            manual=manual,
            reset_stats=reset_accumulator,
            retain_tags=tags if (reset_accumulator and retain_accumulator) else None,
            stickyness_factor=self.stickyness_factor
            if (reset_accumulator and retain_accumulator)
            else 0.0,
            record_export_history=record_export,
            decision_timestamp=decision_timestamp,
            accumulator_before=accumulator_before,
        )

        # Handle the special case where retain_accumulator adds initial time to tags
        # This matches the old behavior: self.tags_accumulated_time[tag] = self.stickyness_factor*self.min_recording_interval
        if reset_accumulator and retain_accumulator and tags:
            for tag in tags:
                # If tag wasn't in accumulator before (so it has 0 time after reset),
                # initialize it with self.stickyness_factor * self.min_recording_interval
                if self.state.stats.tags_accumulated_time[tag] == timedelta(0):
                    self.state.stats.tags_accumulated_time[tag] = timedelta(
                        seconds=self.stickyness_factor * self.min_recording_interval
                    )

    def _overlapping_ask_away_events(self, event: dict, exclude_exported: bool = False) -> list:
        """Ask-away events from self._ask_away_events overlapping event's time range.

        Returns [] if there are no ask-away events for this tick at all.

        Args:
            event: The event whose [timestamp, timestamp+duration) range to check
            exclude_exported: If True, skip ask-away events already recorded in
                self._exported_answers (used by the "already AFK"
                path in find_next_activity to avoid re-exporting).
        """
        if not getattr(self, "_ask_away_events", None):
            return []

        event_start = event["timestamp"]
        event_end = event_start + event["duration"]
        return [
            ask
            for ask in self._ask_away_events
            if ask["timestamp"] < event_end
            and ask["timestamp"] + ask["duration"] > event_start
            and (not exclude_exported or _answer_key(ask) not in self._exported_answers)
        ]

    def _start_unanswered_afk(self, tags: set, start: datetime, end: datetime) -> None:
        """Track AFK time that no ask-away answer covers, from start, as plain afk."""
        rest_tags = tags | {"~aw"}
        logger.info(f"  Unanswered from {start} to {end}")
        try:
            self.tracker.start_tracking(rest_tags, start)
        except ProtectedIntervalError as e:
            logger.warning(f"  Not exported: {e}")
            return
        if not self.dry_run:
            self.set_timew_info(self.retag_current_interval(fresh=True))
        else:
            self.set_timew_info(
                {
                    "start": start.strftime("%Y%m%dT%H%M%SZ"),
                    "start_dt": start,
                    "tags": rest_tags,
                }
            )

    def _carried_ask_away(
        self, event: dict, overlapping: list | None = None
    ) -> tuple[list, datetime | None]:
        """Answers exported with an earlier AFK period that reach into event.

        Returns them and the latest of their ends, or ([], None) when there
        are none or they cover the whole event.
        """
        if overlapping is None:
            overlapping = self._overlapping_ask_away_events(event)
        carried = [
            ask
            for ask in overlapping
            if ask["timestamp"] < event["timestamp"] and _answer_key(ask) in self._exported_answers
        ]
        carried_end = max((ask["timestamp"] + ask["duration"] for ask in carried), default=None)
        if carried_end is None or carried_end >= event["timestamp"] + event["duration"]:
            return [], None
        return carried, carried_end

    def _answer_tags(self, answer: dict) -> set[str]:
        """The tags of an afk-prompt answer: by the app rules, or its own words."""
        message = answer["data"].get("message", "")
        if not message:
            return set()
        synthetic_event = {
            "timestamp": answer["timestamp"],
            "duration": answer["duration"],
            "data": {"app": "ask-away", "title": message},
        }
        return set(self.tag_extractor.get_app_tags(synthetic_event) or parse_message_tags(message))

    def _export_late_answers(self) -> bool:
        """Record answers that came once live sync was past the time they cover.

        The prompt only appears on the return to the keyboard, and by the time
        it is answered the daemon may have recorded the absence as plain afk or,
        when no watcher noticed it, as whatever was done before.  Answers from
        before the daemon started are left to `diff`: that time may have been
        corrected by hand since.

        Returns:
            True if anything was recorded
        """
        passed = self._pipeline.answers_before(self.state.last_tick)
        late = [a for a in passed if _answer_key(a) not in self._exported_answers]
        self._exported_answers.update(_answer_key(a) for a in late)
        if not self._old_answers_noted:
            self._old_answers_noted = True
            return False
        late = [a for a in late if a["data"].get("message")]
        if not late:
            return False

        periods = self._pipeline.answered_afk_periods(late)
        recorded = [self._record_late_answer(answer, periods, passed) for answer in late]
        return any(recorded)

    def _late_answer_parts(
        self,
        answer: dict,
        periods: list[tuple[datetime, datetime]],
        known: list[dict],
    ) -> list[tuple[datetime, datetime]]:
        """The parts of a late answer that were AFK, one for each AFK period.

        The answer starts with its AFK period if that began up to
        UNANSWERED_REST_MIN before it and no other answer lies between.
        """
        start, end = get_event_range(answer)
        # Watchers disagree by seconds on an edge.  Activity too short to be
        # recorded does not part two periods either.
        merged: list[tuple[datetime, datetime]] = []
        for afk_start, afk_end in sorted(periods):
            if merged and afk_start - merged[-1][1] < timedelta(
                seconds=self.min_recording_interval
            ):
                merged[-1] = (merged[-1][0], max(merged[-1][1], afk_end))
            else:
                merged.append((afk_start, afk_end))

        parts = []
        for afk_start, afk_end in merged:
            if afk_start >= end or afk_end <= start:
                continue
            between = any(
                other_start < start and other_end > afk_start
                for other_start, other_end in map(get_event_range, known)
            )
            if start - afk_start > UNANSWERED_REST_MIN or between:
                afk_start = max(start, afk_start)
            parts.append((afk_start, min(end, afk_end)))
        return parts

    def _record_late_answer(
        self,
        answer: dict,
        periods: list[tuple[datetime, datetime]],
        known: list[dict],
    ) -> bool:
        """Put a late answer in place of what the exporter recorded for its time.

        Only AFK time is replaced, and nothing the exporter does not own.

        Args:
            answer: The afk-prompt answer
            periods: The AFK periods around it
            known: All answers of that time, this one included
        """
        # TimeWarrior counts whole seconds, and an interval from X to X
        # would delete the one starting at X
        parts = [
            (start.replace(microsecond=0), end.replace(microsecond=0))
            for start, end in self._late_answer_parts(answer, periods, known)
        ]
        parts = [(start, end) for start, end in parts if start < end]
        if not parts:
            return False

        end = parts[-1][1]
        protected = self.tracker.protected_ranges(parts[0][0], end)
        parts = [free for part in parts for free in subtract_ranges(*part, protected)]
        if not parts:
            self.log(f"Late answer for time tracked by hand, not recorded: {answer}")
            return False

        afk_tags = self.apply_retag_rules({"afk"}) | {"~aw"}
        tags = self.apply_retag_rules(afk_tags | self._answer_tags(answer))
        for part_start, part_end in parts:
            self.log(f"Late answer for {part_start} - {part_end}: {tags}")
            self.tracker.track_interval(part_start, part_end, tags, replace=True)

        nothing_since = self.state.last_known_tick is None or self.state.last_known_tick < end
        if nothing_since and not any(s <= end < e for s, e in protected):
            # Nothing after the absence is recorded yet, and what has been
            # counted includes time from before it.  Go on from its end,
            # as after any AFK period.
            try:
                self.tracker.start_tracking(afk_tags, end)
            except ProtectedIntervalError as e:
                logger.warning(f"Not exported: {e}")
            else:
                self._last_exported_tags = afk_tags
                self._current_interval_forced = True
                self.state.set_afk_state(AfkState.AFK)
                self.state.record_export(start=parts[0][0], end=end, tags=tags, manual=False)
        if not self.dry_run:
            self.set_timew_info(self.retag_current_interval())
        return True

    ## TODO: move all dealings with statistics to explicit statistics-handling methods
    def ensure_tag_exported(
        self,
        tags: set[str] | str,
        event: dict,
        since: datetime | None = None,
        accumulator_before: dict | None = None,
    ) -> None:
        if since is None:
            since = event["timestamp"]

        if isinstance(tags, str):
            tags = {tags}

        # Only perform validation checks if state has been initialized
        if self.state.last_start_time is not None and self.state.last_known_tick is not None:
            ## Now, the previously tagged thing has been running (at least) since self.last_known_tick,
            ## no matter if we have activity supporting it or not since self.last_known_tick.
            last_activity_run_time = since - self.state.last_start_time

            ## We'd like to compare with self.total_time_known_event, but it's counted from the end of the previous event to the end of the current event
            tracked_gap = event["timestamp"] + event["duration"] - self.state.last_known_tick

            ## if the time tracked is significantly less than the minimum
            ## time we're supposed to track, something is also probably
            ## wrong and should be investigated
            if (
                tags != {"afk"}
                and not self.state.is_afk()
                and not self.state.manual_tracking
                and not self._current_interval_forced
                and last_activity_run_time.total_seconds() < self.min_recording_interval - 3
            ):
                self._log_in_batch_else_breakpoint(
                    f"last_activity_run_time ({last_activity_run_time.total_seconds()}s) < min_recording_interval-3 ({self.min_recording_interval - 3}s) - normal in batch/diff mode",
                    f"last_activity_run_time ({last_activity_run_time.total_seconds()}s) < self.min_recording_interval-3 ({self.min_recording_interval - 3}s), last_start_time={self.state.last_start_time}, since={since}",
                    event=event,
                )

            ## If the tracked time is less than the known events time we've counted
            ## then something is a little bit wrong.
            ## Use small tolerance (10ms) for floating point/timestamp rounding errors
            rounding_tolerance = timedelta(milliseconds=10)
            if (
                tags != {"afk"}
                and tracked_gap + rounding_tolerance < self.state.stats.known_events_time
            ):
                self.breakpoint(
                    f"tracked_gap ({tracked_gap.total_seconds()}s) < known_events_time ({self.state.stats.known_events_time.total_seconds()}s) for event {event['data']}, last_known_tick={self.state.last_known_tick}, event_start={event['timestamp']}, event_end={event['timestamp'] + event['duration']}"
                )

            ## If the time tracked is way longer than the known events time we've counted
            ## then we have too much unknown activity - tag it as UNKNOWN
            if (
                tags != {"afk"}
                and tracked_gap.total_seconds() > self.max_mixed_interval
                and self.state.stats.known_events_time / tracked_gap < MIN_KNOWN_ACTIVITY_RATIO
                and not self.state.manual_tracking
            ):
                self.log(
                    f"Large gap ({tracked_gap.total_seconds()}s) with low known activity ({(self.state.stats.known_events_time / tracked_gap):.1%}), tagging as UNKNOWN",
                    event=event,
                    level=logging.WARNING,
                )
                tags = {"UNKNOWN", "not-afk"}

        # min_recording_interval is what the accumulator waits for before it
        # switches; an interval it did not choose may be replaced sooner.
        self._current_interval_forced = (
            "afk" in tags
            or "UNKNOWN" in tags
            or "afk" in self._last_exported_tags
            or self.state.manual_tracking
        )
        self._last_exported_tags = set(tags)

        if "afk" in tags:
            self.state.set_afk_state(AfkState.AFK)

        # For AFK events, only advance last_known_tick to the START of the interval,
        # not the END. This prevents skipping window events that occurred during AFK.
        # AFK events overlap with window events (user AFK while window active).
        # NOTE: For AFK events, export recording is deferred until after ask-away tags
        # are computed (see below) to include the full tags and proper duration.
        if "afk" in tags:
            self.set_known_tick_stats(
                start=since,
                end=since,
                tags=tags,
                reset_accumulator=True,
                record_export=False,  # Deferred - will record after ask-away tags computed
            )
        else:
            self.set_known_tick_stats(
                event=event,
                start=since,
                tags=tags,
                reset_accumulator=True,
                record_export=True,
                accumulator_before=accumulator_before,
            )

        # Reset statistics counters at the start of new tracking cycle
        # This ensures known_events_time only tracks events since the last export
        # and makes the validation assertions meaningful
        self.state.stats.reset(retain_tags=tags)

        # Update timew_info (either from actual timew or maintain simulated state in dry-run)
        if not self.dry_run:
            self.set_timew_info(self.retag_current_interval())

        ## Special logic with 'override', 'manual' and 'unknown' should be documented or removed!
        if self.timew_info is not None:
            if "override" in self.timew_info["tags"]:
                return
            if "manual" in self.timew_info["tags"] and "unknown" in tags:
                return
            # Don't skip early if this is an AFK event that might have ask-away overlap
            # We need to check for ask-away tags first
            if set(tags).issubset(self.timew_info["tags"]) and "afk" not in tags:
                return
        tags = self.apply_retag_rules(tags)
        assert not self.tag_extractor.check_exclusive_groups(tags)

        # Look up ask-away message(s) for this event and extract tags from them.
        # This must happen BEFORE the final_tags comparison below, so that
        # ask-away tags are included in the comparison.
        ask_away_tags = set()
        overlapping_ask_away_events = (
            self._overlapping_ask_away_events(event) if "afk" in tags else []
        )
        # An answer exported with an earlier AFK period may reach a few
        # seconds into this one.  It was tracked there already; this period
        # starts where it ends, and must not take its tags.
        carried, carried_end = self._carried_ask_away(event, overlapping_ask_away_events)
        if carried_end is not None:
            overlapping_ask_away_events = [
                ask for ask in overlapping_ask_away_events if ask not in carried
            ]
            since = max(since, carried_end)
        # Multiple overlapping answers - e.g. two separate non-split ask-away
        # replies within one merged AFK period, or a user-initiated split - each
        # need their own tracked interval at their own timestamp; a single merged
        # interval can only ever carry one answer's tags (see
        # CODE_REVIEW_2026-07-12.md #2: with >1 non-split answers, only the first
        # was ever applied and the rest were silently, permanently dropped).
        use_multi_interval_ask_away = len(overlapping_ask_away_events) > 1 or (
            len(overlapping_ask_away_events) == 1
            and overlapping_ask_away_events[0]["data"].get("split", False)
        )

        if overlapping_ask_away_events and not use_multi_interval_ask_away:
            # Single non-split answer: fold its tags into this one interval.
            ask_event = overlapping_ask_away_events[0]
            ask_away_tags = self._answer_tags(ask_event)
            # Mark this ask-away event as exported so the outer loop
            # does not re-export it in a subsequent "already AFK" call.
            self._exported_answers.add(_answer_key(ask_event))

        # Check if tags are exactly the same as current tags (after rule application)
        # This prevents redundant timew start commands when tags haven't changed
        final_tags = tags | {"~aw"} | ask_away_tags  # Add ~aw tag and ask-away tags

        # Record the deferred AFK export now that we have final_tags computed
        # For AFK events, use the proper end time (event end, not just since)
        if "afk" in tags:
            afk_end = event["timestamp"] + event["duration"]
            self.state.record_export(
                start=since,
                end=afk_end,
                tags=final_tags,
                reset_stats=False,  # Already reset above
                record_export_history=True,
            )

        # Skip early return if there are overlapping ask-away events that need
        # their own interval(s) - the multi-interval handler below must run even
        # when final_tags happens to equal timew_info["tags"] (e.g. both are
        # {afk, ~aw}).
        if (
            self.timew_info is not None
            and final_tags == self.timew_info["tags"]
            and not use_multi_interval_ask_away
        ):
            return

        # Handle ask-away answers that need their own interval: either the user
        # explicitly split the AFK period (split=True), or more than one non-split
        # answer overlaps the same AFK event. Each gets its own tracked interval
        # at its own timestamp.
        if use_multi_interval_ask_away:
            # Chronological order.  Not by split_index: an answer reaching a
            # few seconds into the next AFK period overlaps it too, and mixing
            # two splits by index sends tracking back in time.
            sub_events = sorted(overlapping_ask_away_events, key=lambda e: e["timestamp"])

            logger.info(f"Found {len(sub_events)} ask-away activities for AFK period")

            # Answers exported by an earlier call for this event are not
            # started again (snapshot: a later answer at the same second of
            # this very call must still be exported).
            already_exported = set(self._exported_answers)

            # Time before the first answer, after an answer carried in from
            # the previous AFK period, is unanswered too.
            if carried_end is not None and (
                sub_events[0]["timestamp"] - carried_end > UNANSWERED_REST_MIN
            ):
                self._start_unanswered_afk(tags, carried_end, sub_events[0]["timestamp"])

            # For each answer, create a separate tracking entry
            for i, sub_event in enumerate(sub_events):
                message = sub_event["data"].get("message", "")
                if not message:
                    continue
                if _answer_key(sub_event) in already_exported:
                    continue

                # The tags for this specific activity
                sub_tags = tags | {"~aw"} | self._answer_tags(sub_event)

                # Start tracking for this activity with its specific timestamp
                sub_since = sub_event["timestamp"]
                logger.info(
                    f"  Ask-away {i + 1}/{len(sub_events)}: '{message}' "
                    f"at {sub_since} ({sub_event['duration']})"
                )
                try:
                    self.tracker.start_tracking(sub_tags, sub_since)
                except ProtectedIntervalError as e:
                    # Hand-entered data in the way.  Skipping one block keeps
                    # the daemon alive; exiting here crash-loops it, since the
                    # offending interval is still there on the next restart.
                    logger.warning(f"  Not exported: {e}")
                    continue
                self._exported_answers.add(_answer_key(sub_event))

                # Update state after each answer (simulate sequential tracking)
                if not self.dry_run:
                    self.set_timew_info(self.retag_current_interval(fresh=True))
                else:
                    self.set_timew_info(
                        {
                            "start": sub_since.strftime("%Y%m%dT%H%M%SZ"),
                            "start_dt": sub_since,
                            "tags": sub_tags,
                        }
                    )

                # An answer covers only its own duration: whatever follows it
                # before the next answer (or the end of the AFK period) is
                # unanswered, and must not carry this answer's tags.
                sub_end = sub_event["timestamp"] + sub_event["duration"]
                if i + 1 < len(sub_events):
                    next_start = sub_events[i + 1]["timestamp"]
                else:
                    next_start = event["timestamp"] + event["duration"]
                if next_start - sub_end > UNANSWERED_REST_MIN:
                    self._start_unanswered_afk(tags, sub_end, next_start)

            # Handled - return early, don't call start_tracking again
            return

        # Start tracking with the final tags
        try:
            self.tracker.start_tracking(final_tags, since)
        except ProtectedIntervalError as e:
            # See above: refusing protects the user's data, exiting would only
            # crash-loop the daemon against a state that never changes.
            logger.warning(f"Not exported: {e}")
            return

        # Update timew_info after command
        if not self.dry_run:
            self.set_timew_info(self.retag_current_interval(fresh=True))
        else:
            # In dry-run mode, simulate the timew_info state as if the command was executed
            self.set_timew_info(
                {"start": since.strftime("%Y%m%dT%H%M%SZ"), "start_dt": since, "tags": final_tags}
            )

    def pretty_accumulator_string(self) -> str:
        a = self.state.stats.tags_accumulated_time
        tags = [x for x in a if a[x].total_seconds() > self.min_tag_recording_interval]
        tags.sort(key=lambda x: -a[x])
        return "\n".join([f"{x}: {a[x].total_seconds():5.1f}s" for x in tags])

    def log(
        self, msg: str, tags=None, event=None, ts=None, level: int = logging.INFO, extra=None
    ) -> None:
        """
        Log a message with context about the current event and state.

        Args:
            msg: The log message
            tags: Optional tags being processed
            event: Optional event being processed
            ts: Optional timestamp (defaults to event timestamp if not provided)
            level: Logging level (default: INFO, use logging.WARNING for bold, logging.ERROR for critical)
        """
        if not extra:
            extra = {}

        # Build extra context for structured logging
        extra.update(
            {
                "last_tick": ts2strtime(self.state.last_tick)
                if self.state.last_tick
                else "XX:XX:XX",
            }
        )

        if ts:
            extra["ts"] = ts2strtime(ts)

        if event:
            extra["event_start"] = event["timestamp"]
            extra["event_stop"] = event["timestamp"] + event["duration"]
            extra["event_duration"] = f"+ {event['duration'].total_seconds():6.1f}s"
            if event.get("data"):
                extra["event_data"] = event["data"]

        if tags:
            extra["tags"] = tags

        # Log with appropriate level
        logger.log(level, msg, extra=extra)

    def retag_current_interval(self, fresh: bool = False) -> dict | None:
        """Get current tracking and apply retag rules if needed.

        Rules are re-applied to an open interval only when it gained tags,
        so a tag the user removes afterwards stays removed -- e.g. the waybar
        click that runs `timew untag ~css_class:blinking` to dismiss the
        blinking.

        Args:
            fresh: The exporter just started this interval, so apply the
                rules even if an earlier interval had the same start.

        Returns:
            Updated tracking info, or None if no active tracking
        """
        # Get current tracking
        timew_info = self.tracker.get_current_tracking()

        if timew_info is None:
            return None

        # Tags removed since the rules last ran stay removed; tags added
        # (e.g. `timew tag @1 ...`) get the rules applied to them.
        source_tags = set(timew_info["tags"])
        if self._retagged_interval is not None and not fresh:
            start, seen_tags = self._retagged_interval
            if timew_info["start"] == start and source_tags <= seen_tags:
                return timew_info

        # Apply retag rules
        new_tags = self.apply_retag_rules(source_tags)

        # Retag if tags changed; mark the interval only once that succeeded
        if new_tags != source_tags:
            self.tracker.retag(new_tags)
        self._retagged_interval = (timew_info["start"], frozenset(new_tags))
        if new_tags == source_tags or self.dry_run:
            return timew_info

        # Get updated info
        timew_info = self.tracker.get_current_tracking()
        # The user may legitimately touch timew during the grace
        # period (that is what it is for), so a mismatch is no error.
        if timew_info and set(timew_info["tags"]) != new_tags:
            logger.warning(
                f"Interval changed during retag: expected {new_tags}, got {timew_info['tags']}"
            )

        return timew_info

    def _afk_change_stats(self, afk, tags, event):
        """
        Internal method used from check_and_handle_afk_state_change.
        Reset statistics counters when coming/going afk.
        """
        # Determine new AFK state
        if afk == "afk":
            new_state = AfkState.AFK
        elif afk == "not-afk":
            new_state = AfkState.ACTIVE
        else:
            # Handle unexpected states - default to UNKNOWN->ACTIVE transition
            logger.warning(f"Unexpected afk value: {afk}, treating as 'not-afk'")
            new_state = AfkState.ACTIVE

        # Calculate event end time
        event_end = event["timestamp"] + event["duration"]

        # Delegate to StateManager
        self.state.handle_afk_transition(
            new_state=new_state,
            current_time=event_end if tags == {"afk"} else event["timestamp"],
            reason=f"AFK change: {afk}, tags: {tags}",
        )

    def check_and_handle_afk_state_change(self, tags, event=None):
        """
        * Checks if I've gone afk or returned to keyboard
        * Resets the statistics that should be reset if I'm coming or leaving
        * Exports the tracking, if applicable
        * Returns False if the event/tags needs further handling
        * Returns True if all logic has been handled in this function, meaning that the event/tags does not need further handling
        """
        if not tags:  ## Not much to do here.  Except, we could verify that the event is compatible with the afk setting
            return False
        if "afk" in tags and "not-afk" in tags:
            ## Those are exclusive, should not happen!
            self.breakpoint()
        if self.state.afk_state == AfkState.UNKNOWN:
            ## Program has just been started, and we don't know if we're afk or not
            if tags == {"afk"} and self.batch_mode:
                ## A historical range opening on an AFK period (diff widens its
                ## range to one) has nothing else that would record it.
                self._go_afk(tags, event)
                return True
            if "afk" in tags:
                self.state.set_afk_state(AfkState.AFK)
            if "not-afk" in tags:
                self.state.set_afk_state(AfkState.ACTIVE)
            ## unless tags are { 'afk' } or { 'non-afk' } we'll return False
            ## to indicate that we haven't handled any state change, and that
            ## the tags still needs handling
            return self.state.afk_state != AfkState.UNKNOWN and len(tags) == 1
        if self.state.is_afk():
            if tags == {"afk"}:
                ## We're already afk, but got another afk event.
                ## This can happen with overlapping AFK periods or out-of-order events.
                ## In batch/diff mode this is normal - just update the stats.
                self.log(
                    "Received AFK event while already in AFK state - likely overlapping AFK periods",
                    event=event,
                    level=logging.DEBUG,
                )
                self._afk_change_stats("afk", tags, event)
                return True
            if self.timew_info is None:
                ## Nothing is currently being tracked in TimeWarrior at all (e.g. right
                ## after program startup, or after a manual `timew stop`). That's not
                ## evidence of desync - there's no interval whose tags we could compare
                ## against - so unlike the "tracking something, but missing afk tag"
                ## case below, this is normal in sync mode too.
                self.log(
                    "Internal state shows AFK but TimeWarrior isn't tracking anything - normal after startup/timew stop",
                    event=event,
                    level=logging.DEBUG,
                )
            elif "afk" not in self.timew_info["tags"]:
                ## I'm apparently afk, but we're tracking something else in timew?
                ## In batch/diff mode with historical data, this can happen when:
                ## - Processing events from the past and building up state
                ## - TimeWarrior's current state doesn't match the historical timestamp
                ## - In dry-run mode where we haven't applied changes yet
                self._log_in_batch_else_breakpoint(
                    "Internal state shows AFK but TimeWarrior not tracking afk tag - normal in batch/diff mode",
                    event=event,
                )
            if "not-afk" in tags:
                self._afk_change_stats("not-afk", tags, event)
                self.log(
                    f"You have returned to the keyboard after {(event['timestamp'] - self.state.last_start_time).total_seconds()}s absence",
                    event=event,
                )
                ## Some possibilities when tags != {'not-afk'}:
                ## 1) We have returned from the keyboard without the 'not-afk' special event triggered?
                ## 2) We're catching up some "ghost tracking" of window events while we're afk?
                ## 3) The 'not-afk' special event is not in the right order in the event queue?
                ## 4) The data from the afk/not-afk watcher is unreliable
                ## I think I found out that 3 is normal, but we may want to investigate TODO
                return tags == {"not-afk"}
        else:  ## We're not afk
            if tags == {"not-afk"}:
                ## Check this up manually.  Possibilities:
                ## 1) We're wrongly marked as 'not-afk' while we've actually been afk
                ## 2) The 'not-afk' special event is not in the right order in the event queue?
                ## 3) The data from the afk/not-afk watcher is unreliable
                ## I think I found 2 is normal, but we may want to investigate TODO
                return True
            elif tags == {"afk"}:
                ## Meaning we've just gone afk.
                self._go_afk(tags, event)
                return True
            elif "afk" in tags:
                ## We've gone afk ... in some weird way?
                self._afk_change_stats("afk", tags, event)
                self.breakpoint()
                return False
            else:
                ## We're not afk and we've not gone afk
                return False

        return False

    def _since_after_afk(self, event: dict) -> datetime | None:
        """Where an interval exported at event starts, if it follows AFK time.

        Right after an AFK period, whatever comes next began where the period
        ended (last_known_tick, where the accumulator starts too); started at
        event, the AFK tags would cover time at the keyboard.  None, for the
        event's own start, anywhere else: after a task, and after an interval
        started by hand once the AFK period was over, which is what timew is
        tracking then.
        """
        if (
            self.timew_info is not None
            and "afk" in self.timew_info["tags"]
            and self.state.last_known_tick is not None
            and self.state.last_known_tick < event["timestamp"]
        ):
            return self.state.last_known_tick
        return None

    def _go_afk(self, tags: set, event) -> None:
        self.ensure_tag_exported(tags, event)
        self._afk_change_stats("afk", tags, event)
        self.log(f"You're going to be afk for at least {event['duration']}s", event=event)

    def find_tags_from_event(self, event) -> TagResult:
        """Extract tags from an event.

        Returns:
            TagResult with:
            - IGNORED if event too short (unless accumulated time in same context is significant)
            - NO_MATCH if event processed but no tags found
            - MATCHED if tags were extracted

        Short event handling:
            Brief window switches while searching for the right window are ignored.
            However, staying in one app with rapid title changes (e.g., flipping through
            photos in feh) should NOT be ignored - that's legitimate activity.

            We track consecutive short events by (app, tags) context. If the wall-clock
            time span of these events exceeds ignore_interval, we treat them as significant.
        """
        # First, always determine what tags the event would have
        # (we need this before deciding whether to ignore)
        # Use tag_extractor.get_tags() to ensure single source of truth for tag extraction
        tags = self.tag_extractor.get_tags(event)

        is_short = event["duration"].total_seconds() < self.ignore_interval

        if is_short:
            # Build context key: (app, frozenset of tags or None if unmatched)
            app = event["data"].get("app", "unknown")
            tags_key = frozenset(tags) if tags and tags is not False else None
            current_context = (app, tags_key)
            event_time = event["timestamp"]
            event_end = event_time + event["duration"]

            if current_context == self._short_event_context:
                # Continue in same context - accumulate
                self._short_event_accumulated += event["duration"]
            else:
                # New context - reset tracking
                self._short_event_context = current_context
                self._short_event_first_time = event_time
                self._short_event_accumulated = event["duration"]

            # Check wall-clock time: from first short event to this event's end
            wall_clock_elapsed = (event_end - self._short_event_first_time).total_seconds()

            if wall_clock_elapsed >= self.ignore_interval:
                # Significant wall-clock time in same context - don't ignore
                # Reset tracking after recognizing significant activity
                self._short_event_context = None
                self._short_event_first_time = None
                self._short_event_accumulated = timedelta(0)
                # Fall through to normal tag handling below
            else:
                return TagResult(
                    result=EventMatchResult.IGNORED, reason="Event duration below ignore_interval"
                )
        else:
            # Non-short event resets tracking
            self._short_event_context = None
            self._short_event_first_time = None
            self._short_event_accumulated = timedelta(0)

        # Normal tag result handling
        if tags is False:
            return TagResult(result=EventMatchResult.NO_MATCH, reason="No tag rules matched")

        # Ensure tags is a set (convert if needed for robustness)
        if not isinstance(tags, set):
            tags = set(tags) if tags else set()

        # Empty tags means specialized context was found but no rules matched
        if not tags:
            return TagResult(
                result=EventMatchResult.UNHANDLED,
                reason="Specialized context found but no rules matched",
            )

        return TagResult(result=EventMatchResult.MATCHED, tags=tags)

    def _clip_to_last_known_tick(self, event):
        """Clip a non-AFK event to start no earlier than last_known_tick.

        In batch/diff mode (and for the ongoing "current" event in live sync)
        the pipeline can return a window event that started before
        last_known_tick but ends after it -- e.g. when the AFK heartbeat that
        should have split it is too short to pass the max_mixed_interval
        filter on a later pipeline call. Downstream duration accounting
        (known_events_time, tag accumulation) must only count the portion
        within the current tracking interval, or it violates the
        known_events_time <= tracked_gap invariant.

        Returns the clipped event (a new dict; the input is not mutated), or
        None if the event ends at or before last_known_tick (nothing new to
        process). AFK events and events already starting at/after
        last_known_tick are returned unchanged.
        """
        if "status" in event["data"] or self.state.last_known_tick is None:
            return event
        if event["timestamp"] >= self.state.last_known_tick:
            return event
        event_end = event["timestamp"] + event["duration"]
        if event_end <= self.state.last_known_tick:
            return None
        return {
            **event,
            "timestamp": self.state.last_known_tick,
            "duration": event_end - self.state.last_known_tick,
        }

    def _process_current_event_incrementally(self, event):
        """
        Process the current ongoing event in an idempotent way.

        Since the current event's duration increases on each loop,
        we track what we've already processed and only handle the delta.

        This ensures the program is "snappy" (processes current events immediately)
        while remaining idempotent (doesn't duplicate work when the same event
        comes back with increased duration).

        Args:
            event: The current ongoing event from ActivityWatch
        """
        # Clip like completed events are in find_next_activity: an ongoing
        # event can equally start before last_known_tick (e.g. it spans an
        # AFK export boundary), and clipping here keeps the timestamp used
        # for the current_event_timestamp dedup key consistent with what the
        # completed_events loop will clip it to once this event finishes and
        # reappears there.
        clipped_event = self._clip_to_last_known_tick(event)
        if clipped_event is None:
            # Entirely before last_known_tick — nothing new to process
            return
        event = clipped_event

        event_start = event["timestamp"]
        current_duration = event["duration"]

        # Check if this is the same ongoing event as last time
        if self.state.current_event_timestamp == event_start:
            # Same event - calculate the incremental duration
            already_processed = self.state.current_event_processed_duration
            new_duration = current_duration - already_processed

            if new_duration <= timedelta(0):
                # No new duration to process
                return

            # Create a synthetic event with just the new duration
            # The timestamp is adjusted to start where we left off
            incremental_event = event.copy()
            incremental_event["duration"] = new_duration
            incremental_event["timestamp"] = event_start + already_processed

            # Process the incremental part
            tag_result = self.find_tags_from_event(incremental_event)

            if tag_result and not self.check_and_handle_afk_state_change(
                tag_result.tags, incremental_event
            ):
                # Add to known events time (only for non-AFK events to avoid double-counting)
                if "status" not in incremental_event["data"]:
                    self.state.stats.known_events_time += new_duration

                # Apply retagging rules
                tags = self.apply_retag_rules(tag_result.tags)

                # Accumulate tags from the incremental duration
                for tag in tags:
                    self.state.stats.tags_accumulated_time[tag] += new_duration
                self.state.current_event_counted_duration += new_duration

                self.log(
                    f"Processed incremental {new_duration.total_seconds()}s of current event with tags: {tags}"
                )

            # Update the processed duration
            self.state.current_event_processed_duration = current_duration

        else:
            # New ongoing event - the previous one must have ended
            if self.state.current_event_timestamp is not None:
                # The previous ongoing event has now completed
                # It was already processed incrementally, nothing more to do
                self.log(f"Previous ongoing event completed, starting new event at {event_start}")

            # Start tracking the new ongoing event
            self.state.forget_current_event()
            self.state.current_event_timestamp = event_start

            # Process the entire current event (first time seeing it)
            tag_result = self.find_tags_from_event(event)

            if tag_result and not self.check_and_handle_afk_state_change(tag_result.tags, event):
                # Add to known events time (only for non-AFK events to avoid double-counting)
                if "status" not in event["data"]:
                    self.state.stats.known_events_time += current_duration

                # Apply retagging rules
                tags = self.apply_retag_rules(tag_result.tags)

                for tag in tags:
                    self.state.stats.tags_accumulated_time[tag] += current_duration
                self.state.current_event_counted_duration = current_duration

                self.log(
                    f"Started tracking new current event ({current_duration.total_seconds()}s) with tags: {tags}"
                )

            # Record what we've processed
            self.state.current_event_processed_duration = current_duration

    def _should_skip_event(self, event: dict) -> bool:
        """Check if event should be skipped due to old timestamp.

        Args:
            event: The event to check

        Returns:
            True if event should be skipped, False otherwise
        """
        # In batch/diff mode with explicit time range, don't skip events based on state
        # Process all events within the requested range
        if self.batch_mode:
            return False

        # Skip events older than last_tick or last_known_tick
        if (self.state.last_tick and event["timestamp"] < self.state.last_tick) or (
            self.state.last_known_tick and event["timestamp"] < self.state.last_known_tick
        ):
            # Always skip not-afk status events with old timestamps (an open lid
            # is one too, and may have been open since before the absence)
            if event["data"].get("status") == "not-afk":
                return True

            # For other events, check additional conditions
            if (
                event["data"] != {"status": "afk"}
                and self.state.last_start_time
                and event["timestamp"] > self.state.last_start_time
            ):
                if event["duration"] > timedelta(seconds=DEBUG_SKIP_THRESHOLD_SECONDS):
                    # Log warning for potentially unexpected long event skip
                    # Only breakpoint if PDB debugging is enabled
                    self.log(
                        f"Skipping long event ({event['duration'].total_seconds()}s) with old timestamp - {event}",
                        event=event,
                        level=logging.WARNING,
                        extra={"once_key": ("skip-long", event["timestamp"], event["duration"])},
                    )
                    if self.enable_pdb:
                        self.breakpoint()
                else:
                    self.log(f"skipping event as the timestamp is too old - {event}", event=event)
                return True

        return False

    def _should_export_accumulator(
        self, interval_since_last_tick: timedelta, event: dict
    ) -> tuple[bool, set[str], datetime, dict[str, timedelta]]:
        """Decide if accumulator should be exported and get tags to export.

        Args:
            interval_since_last_tick: Time since last known tick
            event: Current event being processed

        Returns:
            Tuple of (should_export, tags_to_export, since_timestamp, accumulator_before):
            - should_export: True if accumulator should be exported
            - tags_to_export: Set of tags that should be exported
            - since_timestamp: Timestamp to use for export
            - accumulator_before: Accumulator state before stickyness applied (for reporting)
        """
        # Check if enough time has passed and we have significant tags
        if not (
            interval_since_last_tick.total_seconds() > self.min_recording_interval_adj
            and any(
                x
                for x in self.state.stats.tags_accumulated_time
                if x not in SPECIAL_TAGS
                and self.state.stats.tags_accumulated_time[x].total_seconds()
                > self.min_recording_interval_adj
            )
        ):
            return False, set(), self.state.last_known_tick, {}

        self.log("Emptying the accumulator!")

        # Build set of tags that meet the threshold
        tags = set()

        # TODO: This looks like a bug - we reset tags, and then assert that they are not overlapping?
        assert not self.tag_extractor.check_exclusive_groups(tags)

        # Find minimum threshold that avoids exclusive tag conflicts
        min_tag_recording_interval = self.min_tag_recording_interval
        while self.tag_extractor.check_exclusive_groups(
            {
                tag
                for tag in self.state.stats.tags_accumulated_time
                if self.state.stats.tags_accumulated_time[tag].total_seconds()
                > min_tag_recording_interval
            }
        ):
            min_tag_recording_interval += 1

        # Capture accumulator state BEFORE applying stickyness (for accurate reporting)
        accumulator_before = dict(self.state.stats.tags_accumulated_time)

        # Collect tags above threshold and apply stickyness
        for tag in self.state.stats.tags_accumulated_time:
            if (
                self.state.stats.tags_accumulated_time[tag].total_seconds()
                > min_tag_recording_interval
            ):
                tags.add(tag)
            self.state.stats.tags_accumulated_time[tag] *= self.stickyness_factor

        # If no tags to export (threshold was raised too high to avoid conflicts),
        # don't export but keep the decayed accumulator
        if not tags:
            self.log(
                "Threshold raised to avoid exclusive tag conflicts resulted in no tags to export",
                level=logging.DEBUG,
            )
            return False, set(), self.state.last_known_tick, {}

        # Determine since timestamp
        if self.state.manual_tracking:
            since = event["timestamp"] - self.state.stats.known_events_time + event["duration"]
        else:
            since = self.state.last_known_tick

        return True, tags, since, accumulator_before

    def _handle_tag_result(
        self,
        tag_result: TagResult,
        event: dict,
        num_skipped_events: int,
        total_time_skipped_events: timedelta,
    ) -> tuple[int, timedelta]:
        """Handle the tag extraction result and update counters.

        Args:
            tag_result: The tag extraction result
            event: The event being processed
            num_skipped_events: Current count of skipped events
            total_time_skipped_events: Total duration of skipped events

        Returns:
            Tuple of (num_skipped_events, total_time_skipped_events) after reset/update
        """
        # Handle different tag extraction results
        if tag_result.result == EventMatchResult.IGNORED:
            num_skipped_events += 1
            total_time_skipped_events += event["duration"]
            # Track ignored events for analyze reporting
            self.state.stats.ignored_events_count += 1
            self.state.stats.ignored_events_time += event["duration"]
            if total_time_skipped_events.total_seconds() > self.min_recording_interval:
                self.breakpoint()
            return num_skipped_events, total_time_skipped_events

        if tag_result.result in (EventMatchResult.NO_MATCH, EventMatchResult.UNHANDLED):
            self.state.stats.unknown_events_time += event["duration"]
            # Track unmatched event if requested (for analyze command)
            # Note: We track ALL NO_MATCH and UNHANDLED events here, even ones that later get
            # exported as UNKNOWN tags, because they represent unmatched activity
            if self.show_unmatched:
                self.unmatched_events.append(event)
            if self.state.stats.unknown_events_time.total_seconds() > self.max_mixed_interval * 2:
                # Significant unknown activity - tag it as UNKNOWN
                self.log(
                    f"Significant unknown activity ({self.state.stats.unknown_events_time.total_seconds()}s), tagging as UNKNOWN",
                    event=event,
                )
                self.ensure_tag_exported(
                    {"UNKNOWN", "not-afk"}, event, self._since_after_afk(event)
                )
                self.state.stats.unknown_events_time = timedelta(0)
            else:
                result_type = (
                    "unhandled" if tag_result.result == EventMatchResult.UNHANDLED else "unknown"
                )
                self.log(
                    f"{self.state.stats.unknown_events_time.total_seconds()}s {result_type} events.  Data: {event['data']} - ({num_skipped_events} smaller events skipped, total duration {total_time_skipped_events.total_seconds()}s)",
                    event=event,
                )
        else:
            # EventMatchResult.MATCHED
            self.log(
                f"{event['data']} - tags found: {tag_result.tags} ({num_skipped_events} smaller events skipped, total duration {total_time_skipped_events.total_seconds()}s)"
            )

        # Reset counters after handling non-IGNORED events
        return 0, timedelta(0)

    def _update_tag_accumulator(
        self, tag_result: TagResult, event: dict, already_counted: timedelta = timedelta(0)
    ) -> None:
        """Update the tag accumulator with tags from the event.

        Args:
            tag_result: The tag extraction result
            event: The event being processed
            already_counted: How much of the event was accumulated while it was
                the ongoing event (see _take_over_current_event)
        """
        if tag_result:
            tags = self.apply_retag_rules(tag_result.tags)
            for tag in tags:
                self.state.stats.tags_accumulated_time[tag] = max(
                    timedelta(0),
                    self.state.stats.tags_accumulated_time[tag]
                    + event["duration"]
                    - already_counted,
                )

    def _count_completed_event(self, event: dict) -> timedelta:
        """Add a completed event's new duration to known_events_time.

        Returns how much of it was already counted while it was ongoing.
        """
        already_counted = self._take_over_current_event(event)
        self.state.stats.known_events_time = max(
            timedelta(0),
            self.state.stats.known_events_time + event["duration"] - already_counted,
        )
        return already_counted

    def _take_over_current_event(self, event: dict) -> timedelta:
        """How much of a completed event was already counted while it was ongoing.

        When the completed event is the one last seen as the ongoing event,
        its tracking is cleared and the duration counted for it is returned:
        only the rest is new.  That can exceed the event's duration — once the
        AFK period after it arrives, the idle-timeout countdown is cut from
        the event — and the difference must then be taken back.
        """
        if self.state.current_event_timestamp != event["timestamp"]:
            return timedelta(0)
        counted = self.state.current_event_counted_duration
        self.state.forget_current_event()
        return counted

    def find_next_activity(self):
        ## TODO: move all statistics from internal counters and up to the object

        ## Skipped events are events that takes so little time that we ignore it completely.
        ## The counter is nulled out when some non-skipped event comes in.
        ## Used only for debug logging.
        num_skipped_events = 0

        total_time_skipped_events = timedelta(0)

        # Initialize last_tick if None (first call with test data)
        if self.state.last_tick is None and self.start_time:
            self.state.last_tick = self.start_time

        if (
            self._pipeline.is_live
            and self.state.last_tick is not None
            and self._export_late_answers()
        ):
            # Look at the activity since with a fresh cache
            self._last_tick_had_completed_events = True
            return True

        # Update pipeline's last_tick before fetching (may have changed since init)
        self._pipeline.last_tick = self.state.last_tick

        # Fetch and prepare events
        completed_events, current_event = self._pipeline.fetch_and_prepare_events()

        # Get ask-away events for annotation
        self._ask_away_events = self._pipeline.get_ask_away_events()
        if not completed_events and not current_event:
            return False

        cnt = 0
        for event in completed_events:
            # CRITICAL: Always advance last_tick for every event, even if skipped/ignored
            # Otherwise we can get stuck in an infinite loop fetching the same events
            event_end = event["timestamp"] + event["duration"]

            # Skip events with old timestamps
            # Note: We do NOT advance last_tick here because these events are out of order
            # and advancing last_tick would cause time to jump forward incorrectly
            if self._should_skip_event(event):
                continue

            # In batch/diff mode the pipeline returns events that overlap with
            # last_tick — including window events that STARTED before
            # last_known_tick but end after it. Clip such events so every
            # downstream calculation (known_events_time, tag accumulation,
            # long-event export, export `since` timestamp) only counts the
            # portion that falls within the current tracking interval.
            clipped_event = self._clip_to_last_known_tick(event)
            if clipped_event is None:
                # Entirely before last_known_tick — nothing new to process
                continue
            event = clipped_event
            # event_end is the event's true end and is unaffected by clipping
            # (only the start moves forward), already computed above

            tag_result = self.find_tags_from_event(event)

            ## Handling afk/not-afk
            was_afk_before = self.state.is_afk()
            if self.check_and_handle_afk_state_change(tag_result.tags, event):
                ## TODO:
                ## Doh!  Some of the point of moving things to a separate
                ## function is to avoid the below logic here
                ## Returning after handling { 'not-afk' }
                ## and we'll come back and pick up the same event again!
                ## continue after handling { 'afk' } and
                ## we will pick up "ghost" events that should be
                ## ignored.  (we could add some logic to skip handled or skippable events)

                # CRITICAL: Advance last_tick to prevent infinite loop
                # Without this, the next call to find_next_activity() would
                # fetch the same events again from self.state.last_tick
                self.state.last_tick = (
                    event_end
                    if self.state.last_tick is None
                    else max(self.state.last_tick, event_end)
                )

                if self.state.is_afk():
                    # For the "already AFK" path (was_afk_before=True), check for
                    # overlapping ask-away events not yet exported.  The ACTIVE→AFK
                    # path (was_afk_before=False) is already handled inside
                    # check_and_handle_afk_state_change — calling again would double-export.
                    if was_afk_before:
                        new_overlapping = self._overlapping_ask_away_events(
                            event, exclude_exported=True
                        )
                        # An earlier answer ending inside this event leaves
                        # the rest of it unanswered, to be exported as such.
                        if new_overlapping or self._carried_ask_away(event)[1]:
                            self.ensure_tag_exported(tag_result.tags, event)
                            for ask in new_overlapping:
                                self._exported_answers.add(_answer_key(ask))
                    return True
                continue

            # Only count duration for non-AFK events to avoid double-counting
            # (AFK events overlap with window/browser/editor events)
            already_counted = timedelta(0)
            if tag_result and "status" not in event["data"]:
                already_counted = self._count_completed_event(event)

            # Handle the tag result and update counters
            num_skipped_events, total_time_skipped_events = self._handle_tag_result(
                tag_result, event, num_skipped_events, total_time_skipped_events
            )

            # Continue to next event if this was IGNORED
            if tag_result.result == EventMatchResult.IGNORED:
                self.state.last_tick = (
                    event_end
                    if self.state.last_tick is None
                    else max(self.state.last_tick, event_end)
                )
                continue

            ## Ref README, if self.max_mixed_interval is met, ignore accumulated minor activity
            ## (the mixed time will be attributed to the previous work task)
            if tag_result and event["duration"].total_seconds() > self.max_mixed_interval:
                ## Theoretically, we may do lots of different things causing hundred of different independent tags to collect less than the minimum needed to record something.  In practice that doesn't happen.
                # print(f"We're tossing data: {self.tags_accumulated_time}")
                self.ensure_tag_exported(tag_result.tags, event, self._since_after_afk(event))
                # The export reset the statistics that had it counted.
                already_counted = timedelta(0)

            # Calculate interval since last known tick
            # If last_known_tick is None (first event), initialize it to event timestamp or start_time
            if self.state.last_known_tick is None:
                # Initialize last_known_tick to start_time or event timestamp
                self.state.last_known_tick = self.start_time or event["timestamp"]

            interval_since_last_known_tick = (
                event["timestamp"] + event["duration"] - self.state.last_known_tick
            )
            if interval_since_last_known_tick < timedelta(0):
                ## Something is very wrong here, it needs investigation.
                self.breakpoint()
            assert interval_since_last_known_tick >= timedelta(0)

            ## Track things in internal accumulator if the focus between windows changes often
            self._update_tag_accumulator(tag_result, event, already_counted)

            ## Check - if `timew start` was run manually since last "known tick", then reset everything
            # Only update timew_info if not in dry-run mode
            if not self.dry_run:
                self.set_timew_info(self.retag_current_interval())

            # Check if we should export the accumulated tags
            should_export, tags_to_export, since, accumulator_before = (
                self._should_export_accumulator(interval_since_last_known_tick, event)
            )
            if should_export:
                self.log(f"Ensuring tags export, tags={tags_to_export}")
                self.ensure_tag_exported(
                    tags_to_export, event, since, accumulator_before=accumulator_before
                )

            self.state.last_tick = (
                event_end if self.state.last_tick is None else max(self.state.last_tick, event_end)
            )
            cnt += 1

        ## Process the current ongoing event incrementally (idempotent)
        if current_event:
            self._process_current_event_incrementally(current_event)

        # Track whether completed events were processed (used to rate-limit cache rebuilds)
        self._last_tick_had_completed_events: bool = cnt > 0
        # Return True if we processed any events (cnt > 0) or have a current event
        return cnt > 0 or current_event is not None

    def set_timew_info(self, timew_info):
        """Set the current TimeWarrior tracking info.

        Args:
            timew_info: Current interval info, or None if no active tracking
        """
        if timew_info is None:
            # No active tracking
            self.timew_info = None
            return

        if self.state.afk_state == AfkState.UNKNOWN and "afk" in timew_info["tags"]:
            self.state.set_afk_state(AfkState.AFK)
        if self.state.afk_state == AfkState.UNKNOWN and "not-afk" in timew_info["tags"]:
            self.state.set_afk_state(AfkState.ACTIVE)

        foo = self.timew_info
        self.timew_info = timew_info
        if foo != self.timew_info:  ## timew has been run since last
            self.log(
                f"tracking from {ts2strtime(self.timew_info['start_dt'])}: {self.timew_info['tags']}"
            )
            if (
                not self.state.last_known_tick
                or timew_info["start_dt"] > self.state.last_known_tick
            ):
                # reset_accumulator=True: last_known_tick is jumping forward to the
                # manually-started interval, so known_events_time must reset too, or
                # it survives past the point it was measuring and violates the
                # known_events_time <= tracked_gap invariant on the next export.
                self.set_known_tick_stats(
                    start=timew_info["start_dt"],
                    manual=True,
                    tags=timew_info["tags"],
                    reset_accumulator=True,
                )

    def tick(self, process_all: bool = False) -> bool:
        """
        Process one tick of events.

        Args:
            process_all: If True, keep processing until all events are consumed

        Returns:
            bool: True if processing should continue, False if we've reached the end
        """
        # In test mode or dry-run with start_time, skip getting real timew info
        if self.dry_run and self.start_time:
            # Create mock timew_info for test/dry-run mode
            if not self.timew_info:
                mock_start = self.start_time or datetime.now(UTC)
                self.timew_info = {
                    "start": mock_start.strftime("%Y%m%dT%H%M%SZ"),
                    "start_dt": mock_start,
                    "tags": set(),
                }
        elif not self.timew_info:
            # Normal mode or dry-run without start_time - get current timew tracking state
            try:
                self.set_timew_info(self.retag_current_interval())
            except Exception as e:
                # No active tracking - create mock info
                if self.dry_run:
                    logger.debug("No active timew tracking (dry-run mode): %s", e)
                    mock_start = self.start_time or datetime.now(UTC)
                    self.timew_info = {
                        "start": mock_start.strftime("%Y%m%dT%H%M%SZ"),
                        "start_dt": mock_start,
                        "tags": set(),
                    }
                else:
                    raise

        if not self.state.last_tick:
            ## TODO: think more through this.  This is in practice program initialization
            # Use start_time if provided, otherwise use timew start
            if self.start_time:
                self.state.last_tick = self.start_time
            elif self.timew_info:
                self.state.last_tick = self.timew_info["start_dt"]
            else:
                # No active tracking and no start_time - query for last timew interval
                try:
                    intervals = self.tracker.get_intervals(
                        datetime.now(UTC) - timedelta(days=7), datetime.now(UTC)
                    )
                    if intervals:
                        # Find the last interval's end time
                        last_end = max((i["end"] for i in intervals if i["end"]), default=None)
                        if last_end:
                            self.state.last_tick = last_end
                        else:
                            # No completed intervals, use lookback period
                            self.state.last_tick = datetime.now(UTC) - timedelta(hours=1)
                    else:
                        # No intervals found, use lookback period
                        self.state.last_tick = datetime.now(UTC) - timedelta(hours=1)
                except Exception as e:
                    # Query failed, fall back to lookback period
                    self.log(f"Failed to query timew intervals: {e}", level=logging.WARNING)
                    self.state.last_tick = datetime.now(UTC) - timedelta(hours=1)
            self.state.last_known_tick = self.state.last_tick
            self.state.last_start_time = self.state.last_tick

        # In sync mode (no end_time, not test data), enable a rolling event cache
        # to avoid O(N²) fetching.  Without caching, every tick re-fetches all
        # events from last_tick to "now" for every bucket; as last_tick advances
        # the total data fetched grows quadratically with the number of events.
        #
        # Rebuild the cache on every tick so the data is always fresh.  Within a
        # single tick, all get_events() calls (including get_corresponding_event
        # for browser/editor/tmux) are served from the in-memory cache, giving
        # the O(buckets) per-tick cost instead of O(events).  Rebuilding once per
        # tick (rather than once per burst) avoids the staleness problem: without
        # a per-tick rebuild the cache could become arbitrarily stale when an
        # ongoing AFK event keeps find_next_activity() returning True indefinitely,
        # preventing the sleep-triggered reset from ever firing.
        #
        # Rate-limit: when only tracking an ongoing event (no completed events last
        # tick), rebuilding 10× per second is wasteful — the cache is good for 10s.
        # Always rebuild immediately after processing completed events so that the
        # next tick sees up-to-date data.
        if not self.end_time and not self.test_data:
            _now = datetime.now(UTC)
            _last_rebuild: datetime | None = getattr(self, "_last_cache_rebuild", None)
            _elapsed = (_now - _last_rebuild).total_seconds() if _last_rebuild else float("inf")
            _had_completed = getattr(self, "_last_tick_had_completed_events", True)
            if _elapsed >= 10.0 or _had_completed:
                _cache_start = (self.state.last_tick or _now) - CACHE_LOOKBACK_BUFFER
                # Whole status events: an AFK period or an answer longer than
                # the lookback would otherwise seem to start at _cache_start.
                self.event_fetcher.reset_cache(
                    new_range=(_cache_start, _now + CACHE_LOOKAHEAD_MARGIN),
                    whole_status_events=True,
                )
                self._last_cache_rebuild: datetime | None = _now

        # If process_all is True, keep finding activity until there's none left
        if process_all:
            iterations = 0
            max_iterations = 10000  # Safety limit to prevent infinite loops
            while True:
                iterations += 1
                if iterations > max_iterations:
                    self.log(
                        f"ERROR: Reached maximum iteration limit ({max_iterations}). "
                        f"Possible infinite loop detected at last_tick={self.state.last_tick}",
                        level=logging.ERROR,
                    )
                    break

                found_activity = self.find_next_activity()
                if not found_activity:
                    # Check if we've reached end_time
                    if self.end_time and self.state.last_tick < self.end_time:
                        self.log(f"No more events before end_time, advancing to {self.end_time}")
                        self.state.last_tick = self.end_time
                        found_activity = self.find_next_activity()
                    if not found_activity:
                        break
            return False  # All done processing
        else:
            # Single tick processing
            found_activity = self.find_next_activity()

            # If we have an end_time and no new activity was found, check if we should stop
            if not found_activity and self.end_time:
                # Update last_tick to end_time if we've processed everything up to it
                if self.state.last_tick < self.end_time:
                    self.log(f"No more events before end_time, advancing to {self.end_time}")
                    self.state.last_tick = self.end_time
                    # Try one more time to find activity
                    found_activity = self.find_next_activity()

                # If still no activity, we've reached the end
                if not found_activity:
                    self.log(f"Reached end_time {self.end_time}, stopping")
                    return False

            if not found_activity:
                # In dry-run mode without end_time, we can't continue (would loop forever)
                if self.dry_run and not self.end_time:
                    self.breakpoint()
                    raise ValueError(
                        "dry-run mode without end_time would loop forever - this should be prevented by CLI validation"
                    )

                self.log("sleeping, because no events found")
                if not self.dry_run:  # Don't sleep in dry-run mode
                    user_output(
                        f"Waiting for new events (sleeping {self.sleep_interval}s)...",
                        color="white",
                        attrs=["dark"],
                    )
                    sleep(self.sleep_interval)
                # Invalidate rolling cache so the next burst re-fetches fresh data
                if not self.end_time and not self.test_data:
                    self.event_fetcher.reset_cache()
                    # Even within 10 s: uncached, the server clips events to last_tick
                    self._last_cache_rebuild = None

            return True


## TODO: do we need this backward compatibility function?
## not really retag, more like expand tags?  But it's my plan to allow replacement and not only addings
def retag_by_rules(source_tags, cfg=None):
    """Apply retagging rules to expand tags.

    This is a module-level function for backward compatibility.
    Delegates to TagExtractor for the actual logic.

    Args:
        source_tags: Original set of tags
        cfg: Configuration dict (uses global config if None)

    Returns:
        Expanded set of tags after applying retag rules
    """
    if cfg is None:
        cfg = config
    # Create a temporary TagExtractor to use the logic
    temp_extractor = TagExtractor(config=cfg, event_fetcher=None)
    return temp_extractor.apply_retag_rules(source_tags)
