"""The live "Is aw-watcher-window running?" check must stay quiet while AFK.

While the user is away the window watcher rightly reports nothing, so
"No window events found" (or "Window events are stale") is a false alarm,
and it used to be logged every five minutes for the whole absence.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from aw_export_timewarrior import event_pipeline
from aw_export_timewarrior.event_pipeline import EventPipeline, EventPipelineConfig


class FakeFetcher:
    """Serves fixed AFK, window and (optionally) lid events; no ask-away bucket."""

    def __init__(
        self,
        afk_events: list[dict],
        window_events: list[dict],
        lid_events: list[dict] | None = None,
    ) -> None:
        self.bucket_by_client = {
            "aw-watcher-afk": ["aw-watcher-afk_test"],
            "aw-watcher-window": ["aw-watcher-window_test"],
        }
        self.events = {
            "aw-watcher-afk_test": afk_events,
            "aw-watcher-window_test": window_events,
        }
        self.lid_events = lid_events
        if lid_events is not None:
            self.events["aw-watcher-lid_test"] = lid_events

    def get_events(self, bucket_id: str, start=None, end=None, use_cache=True) -> list[dict]:
        return [dict(e, data=dict(e["data"])) for e in self.events[bucket_id]]

    def get_lid_bucket(self) -> str | None:
        return "aw-watcher-lid_test" if self.lid_events is not None else None

    def get_ask_away_bucket(self) -> None:
        return None


def afk_event(start: datetime, end: datetime, status: str) -> dict:
    return {"timestamp": start, "duration": end - start, "data": {"status": status}}


def window_event(start: datetime, end: datetime) -> dict:
    return {"timestamp": start, "duration": end - start, "data": {"app": "foo", "title": "bar"}}


@pytest.fixture
def complaints(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> Callable[[], list[str]]:
    """Collect the window-watcher complaints, from both the log and user output."""
    shown: list[str] = []
    monkeypatch.setattr(event_pipeline, "user_output", lambda msg, **_kw: shown.append(msg))
    caplog.set_level("ERROR", logger=event_pipeline.logger.name)

    def collect() -> list[str]:
        logged = [r.getMessage() for r in caplog.records if "aw-watcher-window" in r.getMessage()]
        return shown + logged

    return collect


def lid_event(start: datetime, end: datetime, lid_state: str) -> dict:
    return {"timestamp": start, "duration": end - start, "data": {"lid_state": lid_state}}


def run_live(
    afk_events: list[dict], window_events: list[dict], lid_events: list[dict] | None = None
) -> None:
    pipeline = EventPipeline(
        event_fetcher=FakeFetcher(afk_events, window_events, lid_events),
        pipeline_config=EventPipelineConfig(enable_afk_gap_workaround=False),
        last_tick=datetime.now(UTC) - timedelta(hours=1),
    )
    pipeline.fetch_and_prepare_events()


NOW = datetime.now(UTC)


def test_no_window_events_while_afk_is_silent(complaints: Callable[[], list[str]]) -> None:
    run_live(
        afk_events=[
            afk_event(NOW - timedelta(minutes=60), NOW - timedelta(minutes=30), "not-afk"),
            afk_event(NOW - timedelta(minutes=30), NOW - timedelta(seconds=10), "afk"),
        ],
        window_events=[],
    )
    assert complaints() == []


def test_stale_window_events_while_afk_is_silent(complaints: Callable[[], list[str]]) -> None:
    run_live(
        afk_events=[
            afk_event(NOW - timedelta(minutes=60), NOW - timedelta(minutes=30), "not-afk"),
            afk_event(NOW - timedelta(minutes=30), NOW - timedelta(seconds=10), "afk"),
        ],
        window_events=[window_event(NOW - timedelta(minutes=60), NOW - timedelta(minutes=30))],
    )
    assert complaints() == []


def test_no_window_events_while_active_still_warns(complaints: Callable[[], list[str]]) -> None:
    run_live(
        afk_events=[
            afk_event(NOW - timedelta(minutes=30), NOW - timedelta(minutes=20), "afk"),
            afk_event(NOW - timedelta(minutes=20), NOW - timedelta(seconds=10), "not-afk"),
        ],
        window_events=[],
    )
    assert any("No window events found" in c for c in complaints())


def test_no_window_events_after_old_afk_still_warns(complaints: Callable[[], list[str]]) -> None:
    """An AFK status that ended long ago says nothing about now.

    If the AFK watcher stopped together with the window watcher, its last
    event may be "afk"; that must not silence the warning.
    """
    run_live(
        afk_events=[
            afk_event(NOW - timedelta(minutes=60), NOW - timedelta(minutes=30), "afk"),
        ],
        window_events=[],
    )
    assert any("No window events found" in c for c in complaints())


def test_no_window_events_with_lid_closed_is_silent(complaints: Callable[[], list[str]]) -> None:
    run_live(
        afk_events=[
            afk_event(NOW - timedelta(minutes=60), NOW - timedelta(minutes=10), "not-afk"),
        ],
        window_events=[],
        lid_events=[lid_event(NOW - timedelta(minutes=10), NOW - timedelta(seconds=5), "closed")],
    )
    assert complaints() == []


def test_stale_window_events_while_active_still_warns(
    complaints: Callable[[], list[str]],
) -> None:
    run_live(
        afk_events=[
            afk_event(NOW - timedelta(minutes=60), NOW - timedelta(seconds=10), "not-afk"),
        ],
        window_events=[window_event(NOW - timedelta(minutes=60), NOW - timedelta(minutes=30))],
    )
    assert any("Window events are stale" in c for c in complaints())
