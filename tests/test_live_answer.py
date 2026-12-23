"""Live sync and afk-prompt answers, as ActivityWatch really serves them.

The server clips every event to the queried range, and an answer is only
there once it has been posted - after the time it covers.
"""

import contextlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from freezegun import freeze_time

from aw_export_timewarrior import aw_client
from aw_export_timewarrior.aw_client import EventFetcher
from aw_export_timewarrior.main import Exporter

CONFIG_FILE = Path(__file__).parent / "fixtures" / "test_config.toml"
T0 = datetime(2025, 1, 1, 9, 0, tzinfo=UTC)

WINDOW = "aw-watcher-window_test"
AFK = "aw-watcher-afk_test"
LID = "aw-watcher-lid_test"
PROMPT = "aw-watcher-afk-prompt_test"


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


class ClippingServer:
    """An ActivityWatch server at a settable time, clipping events like the real one."""

    def __init__(self, events: dict[str, list[tuple]]) -> None:
        """events: bucket -> [(start, end, data[, posted])], times in minutes after T0."""
        self.now = T0
        self.single_fetches = 0
        self.events = {
            bucket: [
                (i, at(start), at(end), data, at(posted[0]) if posted else at(start))
                for i, (start, end, data, *posted) in enumerate(items)
            ]
            for bucket, items in events.items()
        }

    def get_buckets(self) -> dict:
        return {
            b: {"id": b, "client": b.removesuffix("_test"), "last_updated": T0.isoformat()}
            for b in self.events
        }

    def _visible(self, bucket: str) -> list[tuple]:
        return [
            (i, start, min(end, self.now), data)
            for i, start, end, data, posted in self.events[bucket]
            if posted <= self.now
        ]

    def get_events(self, bucket: str, start=None, end=None, limit: int = -1) -> list[dict]:
        result = []
        for i, ev_start, ev_end, data in self._visible(bucket):
            clip_start = max(ev_start, start or ev_start)
            clip_end = min(ev_end, end or ev_end)
            if clip_start <= clip_end:
                result.append(_event(i, clip_start, clip_end, data))
        return result

    def get_event(self, bucket: str, event_id: int) -> dict | None:
        self.single_fetches += 1
        return next((_event(*e) for e in self._visible(bucket) if e[0] == event_id), None)


def _event(event_id: int, start: datetime, end: datetime, data: dict) -> dict:
    return {"id": event_id, "timestamp": start, "duration": end - start, "data": dict(data)}


@pytest.fixture
def serve(monkeypatch):
    def _serve(events: dict[str, list[tuple]]) -> ClippingServer:
        server = ClippingServer(events)
        monkeypatch.setattr(aw_client, "ActivityWatchClient", lambda **_: server)
        return server

    return _serve


def _run_live(server: ClippingServer, until: float, step: float = 0.5, start: float = 0) -> list:
    """Replay live sync, a tick each step minutes; returns the timew commands."""
    commands: list = []
    with freeze_time(at(start)) as clock:
        server.now = at(start)
        exporter = Exporter(
            config_path=CONFIG_FILE,
            dry_run=True,
            start_time=at(start),
            captured_commands=commands,
            enable_assert=False,
            hide_processing_output=True,
        )
        minute = start
        while minute < until:
            minute += step
            clock.move_to(at(minute))
            server.now = at(minute)
            for _ in range(5):
                # A dry run with nothing new to read refuses to sleep; the daemon would.
                with contextlib.suppress(ValueError):
                    exporter.tick()
    return commands


def _starts(commands: list, tag: str) -> list[datetime]:
    return [
        datetime.fromisoformat(cmd[-2]).astimezone(UTC)
        for cmd in commands
        if cmd[1] == "start" and tag in cmd
    ]


def test_answer_to_a_long_absence_starts_with_the_absence(serve) -> None:
    """The answer used to start where the event cache did, half an hour before."""
    server = serve(
        {
            WINDOW: [
                (0, 10, {"app": "Code", "title": "main.py"}),
                (80, 100, {"app": "Code", "title": "main.py"}),
            ],
            AFK: [
                (0, 10, {"status": "not-afk"}),
                (10, 80, {"status": "afk"}),
                (80, 100, {"status": "not-afk"}),
            ],
            PROMPT: [(10, 80, {"message": "navigation"}, 80.2)],
        }
    )

    # No tick between the return at 80 and the answer at 80.2
    commands = _run_live(server, until=90, start=0.25)

    assert _starts(commands, "navigation") == [at(10)]


def test_rolling_cache_restores_events_clipped_at_its_start(serve) -> None:
    server = serve(
        {
            WINDOW: [(0, 60, {"app": "Code", "title": "main.py"})],
            AFK: [(0, 50, {"status": "afk"}), (50, 60, {"status": "not-afk"})],
        }
    )
    server.now = at(60)
    fetcher = EventFetcher()

    fetcher.reset_cache((at(30), at(60)), whole_status_events=True)
    afk, not_afk = fetcher.get_events(AFK, start=at(40))
    assert (afk["timestamp"], afk["duration"]) == (at(0), timedelta(minutes=50))
    assert not_afk["timestamp"] == at(50)
    assert server.single_fetches == 1
    # Windows are only looked at from last_tick on
    assert fetcher.get_events(WINDOW, start=at(40))[0]["timestamp"] == at(30)

    # A range asked for by the user keeps its edge
    fetcher.reset_cache((at(30), at(60)))
    assert fetcher.get_events(AFK, start=at(40))[0]["timestamp"] == at(30)
