"""Live sync and afk-prompt answers, as ActivityWatch really serves them.

The server clips every event to the queried range, and an answer is only
there once it has been posted - after the time it covers.
"""

import contextlib
import itertools
import json
import os
import random
import subprocess
import sys
import time
from collections.abc import Sequence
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


def _run_live(
    server: ClippingServer,
    until: float,
    step: float = 0.5,
    start: float = 0,
    dry_run: bool = True,
    asleep: tuple[float, float] = (0, 0),
    end_time: datetime | None = None,
    by_hand: Sequence[tuple[float, tuple]] = (),
    ticks: int = 5,
) -> list:
    """Replay live sync, a tick each step minutes; returns the timew commands.

    No ticks while the computer is asleep.  by_hand has the minute and
    the arguments of each timew command the user gives on the way.  Like the command
    line, stops when tick() says so: with an end_time, once nothing is new.
    """
    commands: list = []
    commands_by_hand = list(by_hand)
    with freeze_time(at(start)) as clock:
        server.now = at(start)
        exporter = Exporter(
            config_path=CONFIG_FILE,
            dry_run=dry_run,
            start_time=at(start) if dry_run else None,
            end_time=end_time,
            captured_commands=commands,
            enable_assert=False,
            hide_processing_output=True,
        )
        minute = start
        while minute < until:
            minute += step
            if asleep[0] < minute < asleep[1]:
                continue
            while commands_by_hand and minute >= commands_by_hand[0][0]:
                args = commands_by_hand.pop(0)[1]
                subprocess.run(["timew", *args, ":yes"], check=False, capture_output=True)
            clock.move_to(at(minute))
            server.now = at(minute)
            for _ in range(ticks):
                # A dry run with nothing new to read refuses to sleep; the daemon would.
                with contextlib.suppress(ValueError):
                    if not exporter.tick():
                        return commands
    return commands


@pytest.fixture
def sync(serve, timew_sandbox, monkeypatch):
    """Replay the daemon against a scratch database; returns [(start, end, tags)].

    Times are minutes after T0, rounded; the end is None for the open interval.
    """
    # An earlier test changing TZ may have left Python in another zone than timew
    time.tzset()
    monkeypatch.setattr("aw_export_timewarrior.main.sleep", lambda _: None)
    monkeypatch.setenv("AW2TW_MIN_RECORDING_INTERVAL", "90")

    def _sync(
        events: dict[str, list[tuple]],
        until: float,
        before: tuple = (),
        asleep: tuple[float, float] = (0, 0),
        tags: tuple = ("coding", "~aw"),
        end_time: datetime | None = None,
        by_hand: Sequence[tuple[float, tuple]] = (),
        ticks: int = 5,
    ) -> list[tuple]:
        for args in (*before, ("start", at(0).strftime("%Y%m%dT%H%M%SZ"), *tags)):
            subprocess.run(["timew", *args, ":yes"], check=True, capture_output=True)
        _run_live(
            serve(events),
            until,
            dry_run=False,
            asleep=asleep,
            end_time=end_time,
            by_hand=by_hand,
            ticks=ticks,
        )
        return _database()

    return _sync


def _database(digits: int | None = None) -> list[tuple]:
    exported = subprocess.run(["timew", "export"], check=True, capture_output=True, text=True)

    def minute(timestamp: str | None) -> float | None:
        if timestamp is None:
            return None
        parsed = datetime.strptime(timestamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        return round((parsed - T0) / timedelta(minutes=1), digits)

    return [
        (minute(i["start"]), minute(i.get("end")), set(i.get("tags", [])))
        for i in json.loads(exported.stdout)
    ]


def _local(minutes: float) -> str:
    return at(minutes).astimezone().strftime("%Y-%m-%dT%H:%M:%S")


def _spans(intervals: list[tuple], tag: str) -> list[tuple]:
    return [(start, end) for start, end, tags in intervals if tag in tags]


CODE = {"app": "Code", "title": "main.py"}
FOOT = {"app": "foot", "title": "shell"}
ACTIVE = {"status": "not-afk"}
AWAY = {"status": "afk"}
LID_OPEN = {"lid_state": "open", "suspend_state": None, "boot_gap": False}


def _shell(start: int) -> list[tuple]:
    """Shell windows until 100, a new one each second minute."""
    return [(m, m + 2, {**FOOT, "title": f"shell {m}"}) for m in range(start, 100, 2)]


def _unnoticed_absence(*answers: tuple, back: int = 72) -> dict[str, list[tuple]]:
    """Away 10-70, suspended: the AFK watcher records nothing, the lid
    watcher an open lid.  Windows are back from `back` on."""
    return {
        WINDOW: [(0, 10, CODE), *_shell(back)],
        AFK: [(0, 10, ACTIVE), (70, 100, ACTIVE)],
        LID: [(-30, 9.9, LID_OPEN), (9.9, 100, LID_OPEN)],
        PROMPT: list(answers),
    }


def _assert_away_10_to_70(intervals: list[tuple]) -> None:
    ((start, end),) = _spans(intervals, "social")
    ((back, still_open),) = _spans(intervals, "terminal")
    assert start == 10
    # Up to the first two-minute window may go by before work is seen
    assert 70 <= end <= back <= 72
    assert still_open is None
    assert _spans(intervals, "coding") == [(0, 10)]
    # No gap and nothing else in between
    assert {s for s, _, tags in intervals if "afk" in tags} <= {10, end}


# Posted before the first tick after the return, soon after it, and once the
# daemon has exported what came after the absence.
@pytest.mark.parametrize("posted", [72, 73.2, 80.2])
def test_answer_counts_without_an_afk_event(sync, posted) -> None:
    events = _unnoticed_absence((10, 70, {"message": "social"}, posted))
    intervals = sync(events, until=95, asleep=(10.2, 72))

    _assert_away_10_to_70(intervals)


def _diff(server: ClippingServer, until: float) -> list[tuple]:
    """What `diff` suggests, as [(start, end, tags)] like _database()."""
    server.now = at(until)
    exporter = Exporter(
        config_path=CONFIG_FILE,
        dry_run=True,
        start_time=at(0),
        end_time=at(until),
        captured_commands=[],
        enable_assert=False,
        hide_processing_output=True,
    )
    exporter.tick(process_all=True)
    return [
        (
            round((i.start - T0).total_seconds() / 60),
            round((i.end - T0).total_seconds() / 60),
            i.tags,
        )
        for i in exporter.get_suggested_intervals()
    ]


def test_sync_records_what_diff_suggests(sync, serve) -> None:
    events = _unnoticed_absence((10, 70, {"message": "social"}, 80.2))

    assert _spans(sync(events, until=95), "social") == [(10, 70)]
    ((start, _end),) = _spans(_diff(serve(events), until=95), "social")
    assert start == 10


def _two_absences(*answers: tuple, back: int = 30) -> dict[str, list[tuple]]:
    """Away from 10 to `back` and 50-70, at the keyboard in between."""
    between = [(m, min(m + 2, 50), d) for m, _, d in _shell(back) if m < 50]
    return {
        WINDOW: [(0, 10, CODE), *between, *_shell(70)],
        AFK: [
            (0, 10, ACTIVE),
            (10, back, AWAY),
            (back, 50, ACTIVE),
            (50, 70, AWAY),
            (70, 100, ACTIVE),
        ],
        PROMPT: list(answers),
    }


@pytest.mark.parametrize("posted", [70.2, 80.2])
def test_answer_leaves_keyboard_work_within_it(sync, serve, posted) -> None:
    events = _two_absences((10, 70, {"message": "social"}, posted))
    intervals = sync(events, until=95)

    assert _spans(intervals, "social") == [(10, 30), (50, 70)]
    assert _spans(intervals, "terminal") == [(30, 50), (70, None)]
    assert _spans(_diff(serve(events), until=95), "social") == [(10, 30), (50, 70)]


@pytest.mark.parametrize("posted", [70.2, 80.2])
@pytest.mark.parametrize("noticed", [True, False])
def test_answer_starting_with_a_short_absence_leaves_the_work_after_it(
    sync, serve, posted, noticed
) -> None:
    """The first absence is too short to count; the second must not take it in."""
    events = _two_absences((10, 70, {"message": "social"}, posted), back=13)
    if not noticed:
        del events[AFK][1]

    assert _spans(sync(events, until=95), "social") == [(50, 70)]
    assert _spans(_diff(serve(events), until=95), "social") == [(50, 70)]


def test_late_answer_to_a_noticed_absence(sync) -> None:
    """The daemon has closed the plain afk interval when the answer comes."""
    events = {
        WINDOW: [(0, 10, CODE), *_shell(70)],
        AFK: [(0, 10, ACTIVE), (10, 70, AWAY), (70, 100, ACTIVE)],
        PROMPT: [(10, 70, {"message": "bedtime"}, 80.2)],
    }
    intervals = sync(events, until=95)

    assert _spans(intervals, "afk") == [(10, 70)]
    assert _spans(intervals, "bedtime") == [(10, 70)]
    assert _spans(intervals, "terminal") == [(70, None)]


def test_late_answer_leaves_no_sliver_before_it(sync) -> None:
    """The lid closed a few seconds before the last keyboard input ended."""
    events = {
        WINDOW: [(0, 10, CODE), *_shell(70)],
        AFK: [(0, 10, ACTIVE), (10, 70, AWAY), (70, 100, ACTIVE)],
        LID: [(-30, 9.8, LID_OPEN), (9.8, 70, {**LID_OPEN, "lid_state": "closed"})],
        PROMPT: [(10.1, 70, {"message": "bedtime"}, 80.2)],
    }
    intervals = sync(events, until=95)

    assert [tags for start, _, tags in intervals if "afk" in tags] == [{"afk", "bedtime", "~aw"}]


@pytest.mark.parametrize("posted", [72, 80.2])
def test_split_answers_without_an_afk_event(sync, posted) -> None:
    answers = [
        (10, 13, {"message": "tea", "split": True, "split_index": 0}, posted),
        (13, 70, {"message": "social", "split": True, "split_index": 1}, posted),
    ]
    intervals = sync(_unnoticed_absence(*answers), until=95)

    assert _spans(intervals, "tea") == [(10, 13)]
    assert _spans(intervals, "social") == [(13, 70)]


def test_overlapping_answers_the_later_one_takes_over(sync) -> None:
    answers = [
        (10, 40, {"message": "tea"}, 80.2),
        (30, 70, {"message": "social"}, 80.2),
    ]
    intervals = sync(_unnoticed_absence(*answers), until=95)

    assert _spans(intervals, "tea") == [(10, 30)]
    assert _spans(intervals, "social") == [(30, 70)]


@pytest.mark.parametrize("posted", [70.2, 80.2])
def test_answer_overrides_windows_without_keyboard_input(sync, posted) -> None:
    """Something kept changing on the screen while away."""
    events = _unnoticed_absence((10, 70, {"message": "social"}, posted), back=70)
    events[WINDOW][1:1] = [(20, 30, FOOT), (30, 45, CODE), (45, 60, FOOT)]
    intervals = sync(events, until=95)

    _assert_away_10_to_70(intervals)


def test_keyboard_input_ends_an_answer(sync) -> None:
    """An answer reaching past the return does not cover time at the keyboard."""
    events = {
        WINDOW: [(0, 10, CODE), *_shell(40)],
        AFK: [(0, 10, ACTIVE), (10, 40, AWAY), (40, 100, ACTIVE)],
        PROMPT: [(10, 60, {"message": "tea"}, 80.2)],
    }
    intervals = sync(events, until=95)

    assert _spans(intervals, "tea") == [(10, 40)]
    assert _spans(intervals, "terminal") == [(40, None)]


@pytest.mark.parametrize(
    "hand_made, parts",
    [
        ((-60, -30), [(-30, -20)]),
        ((-40, -30), [(-50, -40), (-30, -20)]),
        ((-25, -10), [(-50, -25)]),
        ((-60, -10), []),
    ],
)
def test_late_answer_goes_around_hand_made_intervals(sync, hand_made, parts) -> None:
    before = [("track", _local(hand_made[0]), "-", _local(hand_made[1]), "reading")]
    events = _unnoticed_absence((-50, -20, {"message": "social"}, 2.2))
    intervals = sync(events, until=5, before=before)

    assert _spans(intervals, "reading") == [hand_made]
    assert _spans(intervals, "social") == parts


@pytest.mark.parametrize(
    "tags, posted, noticed",
    [
        (("reading",), 80.2, False),
        (("manual", "reading"), 80.2, False),
        (("override", "reading"), 72, False),
        (("override", "reading"), 80.2, False),
        (("override", "reading"), 80.2, True),
        (("override", "reading", "~aw"), 80.2, False),
    ],
)
def test_late_answer_leaves_an_open_hand_made_interval(sync, tags, posted, noticed) -> None:
    events = _unnoticed_absence((10, 70, {"message": "social"}, posted))
    if noticed:
        events[AFK].insert(1, (10, 70, AWAY))
    # Still open when the answer comes: too little unknown activity to replace it
    mystery = {"app": "Mystery", "title": "asdf"}
    events[WINDOW] = [(7, 9, mystery), (9, 10.2, mystery), (72, 74, mystery), (74, 76, mystery)]
    # Live sync is past the last keyboard input, so it does not see the gap after it
    events[AFK][0] = (0, 8, ACTIVE)
    intervals = sync(events, until=95, tags=tags, asleep=(10.2, 72))

    assert [(start, end) for start, end, _ in intervals] == [(0, None)]
    assert set(tags) <= intervals[0][2]


def test_override_started_on_return_leaves_the_answer_before_it(sync) -> None:
    """Live sync stands back for the override; the absence was before it."""
    events = _unnoticed_absence((10, 70, {"message": "social"}, 72))
    override = (71, ("start", _local(71), "override", "reading"))
    intervals = sync(events, until=95, asleep=(10.2, 72), by_hand=[override])

    assert _spans(intervals, "social") == [(10, 70)]
    assert _spans(intervals, "override") == [(71, None)]


@pytest.mark.parametrize("posted", [72, 73.2, 80.2])
def test_owned_override_started_on_return_is_kept(sync, posted) -> None:
    """The override tag protects also an interval with the exporter's own tag."""
    events = _unnoticed_absence((10, 70, {"message": "social"}, posted))
    override = (71, ("start", _local(71), "override", "reading", "~aw"))
    intervals = sync(events, until=95, asleep=(10.2, 72), by_hand=[override])

    assert _spans(intervals, "social") == [(10, 70)]
    assert _spans(intervals, "override") == [(71, None)]


def test_answer_refused_at_first_is_recorded_around_what_is_hand_made(sync) -> None:
    """A `timew start` on return keeps live sync from starting the answer."""
    events = _unnoticed_absence((10, 70, {"message": "social"}, 71.2))
    by_hand = (70.8, ("start", _local(70.8), "reading"))
    intervals = sync(events, until=95, by_hand=[by_hand], asleep=(10.2, 72))

    assert _spans(intervals, "social") == [(10, 70)]
    assert _spans(intervals, "reading")[0][0] == 71


@pytest.fixture
def dst_night(monkeypatch):
    """T0 is midnight UTC when Sofia leaves DST: 03:00-04:00 comes at 0 and at 60."""
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "Europe/Sofia")
        patch.setattr(sys.modules[__name__], "T0", datetime(2025, 10, 26, tzinfo=UTC))
        yield
    time.tzset()


@pytest.mark.parametrize("answer", [(20, 50), (20, 170), (65, 100)])
@pytest.mark.parametrize("hand_made", [None, (65, 85), (5, 18)])
def test_hour_repeated_at_the_end_of_dst(dst_night, sync, answer, hand_made) -> None:
    start, end = answer
    events = {
        WINDOW: [(-100, start, CODE), *[(m, m + 2, FOOT) for m in range(end, 220, 2)]],
        AFK: [(-100, start, ACTIVE), (start, end, AWAY), (end, 220, ACTIVE)],
        PROMPT: [(start, end, {"message": "social"}, end + 8.2)],
    }
    by_hand = []
    if hand_made:
        times = [at(m).strftime("%Y%m%dT%H%M%SZ") for m in hand_made]
        by_hand = [(hand_made[1], ("track", times[0], "-", times[1], "reading", ":adjust"))]
    intervals = sync(events, until=215, by_hand=by_hand)

    assert _spans(intervals, "reading") == ([hand_made] if hand_made else [])
    away = set(range(start, end)) - set(range(*(hand_made or (0, 0))))
    assert {m for s, e in _spans(intervals, "social") for m in range(s, e)} == away


@pytest.mark.parametrize("tea_end", [10.8, 13])
def test_late_piece_leaves_the_piece_before_it(serve, sync, tea_end) -> None:
    events = _unnoticed_absence(
        (10, tea_end, {"message": "tea", "split": True}, 72),
        (tea_end, 70, {"message": "social", "split": True}, 80.2),
    )
    events[AFK].insert(1, (10, 70, AWAY))
    intervals = sync(events, until=95)

    assert _spans(intervals, "tea") == [(10, round(tea_end))]
    assert _spans(intervals, "social") == [(round(tea_end), 70)]


def test_answer_within_one_second_deletes_nothing(sync) -> None:
    events = _unnoticed_absence((10, 10.01, {"message": "tea"}, 80.2))
    events[AFK].insert(1, (10, 70, AWAY))
    intervals = sync(events, until=95)

    assert _spans(intervals, "tea") == []
    assert _spans(intervals, "afk") == [(10, 72)]


def test_old_answer_is_not_repeated_in_a_bounded_live_sync(sync) -> None:
    """Uncached, the server clips an answer to a new start as time goes."""
    day = 24 * 60
    before = [("track", _local(-day - 60), "-", _local(-day + 120), "corrected", "~aw")]
    events = {
        WINDOW: [(0, 10, CODE), *_shell(10)],
        AFK: [(-day - 60, -day + 120, AWAY), (-day + 120, 100, ACTIVE)],
        PROMPT: [(-day - 60, -day + 120, {"message": "bedtime"}, -day + 121)],
    }
    intervals = sync(events, until=60, before=before, end_time=at(200), ticks=1)

    assert _spans(intervals, "corrected") == [(-day - 60, -day + 120)]
    assert _spans(intervals, "bedtime") == []


def test_answers_given_before_the_daemon_started_are_left_alone(sync) -> None:
    before = [("track", _local(-20), "-", _local(-5), "corrected", "~aw")]
    events = _unnoticed_absence((-20, -5, {"message": "social"}, -4))
    intervals = sync(events, until=60, before=before)

    assert _spans(intervals, "corrected") == [(-20, -5)]
    assert _spans(intervals, "social") == []


def test_answer_posted_in_a_bounded_live_sync(serve) -> None:
    """sync --to a time still to come is live too, without the event cache."""
    server = serve(_unnoticed_absence((10, 70, {"message": "social"}, 80.2)))
    commands = _run_live(server, until=95, end_time=at(200), asleep=(10.2, 72), ticks=1)

    (track,) = [cmd for cmd in commands if cmd[1] == "track"]
    assert track == [
        "timew",
        "track",
        _local(10),
        "-",
        _local(70),
        "afk",
        "social",
        "~aw",
        ":adjust",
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

    ((_, command, start, *_),) = [cmd for cmd in commands if "navigation" in cmd]
    assert (command, start) == ("track", _local(10))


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


# A few by default; more with e.g. AW2TW_TEST_SCENARIOS=300
SCENARIOS = int(os.environ.get("AW2TW_TEST_SCENARIOS", "8"))


def _scenario(seed: int) -> tuple[dict[str, list[tuple]], list[tuple], list[tuple], float]:
    """Random work, absences, answers and timew commands given by hand.

    Returns the events, the (start, end) at the keyboard, the (minute,
    arguments) of the commands, and the end of it all.
    """
    rnd = random.Random(seed)
    windows, status, answers, at_keyboard, commands = [], [], [], [], []
    minute = 0.0
    absences: list[float] = []
    for i in range(5):
        work = rnd.choice([2, 4, 6, 10, 15]) if i else 6
        app = rnd.choice([CODE, FOOT])
        at_keyboard.append((minute, minute + work))
        status.append((minute, minute + work, ACTIVE))
        while minute < at_keyboard[-1][1]:
            end = min(minute + 2, at_keyboard[-1][1])
            windows.append((minute, end, {**app, "title": f"{app['title']} {minute}"}))
            minute = end
        away = rnd.choice([1.2, 3, 5, 8, 20, 40]) if i < 4 else 0
        back = minute + away
        if away and rnd.random() < 0.6:
            status.append((minute, back, AWAY))
        absences.append(minute)
        if away >= 3 and rnd.random() < 0.9:
            # At once, later, or once much more has happened
            posted = back + rnd.choice([0.1, 0.4, 1, 3, 12])
            start = minute - rnd.choice([0, 0, 0.5, 2])
            kind = rnd.choice(["plain", "plain", "split", "nested", "from earlier"])
            if kind == "split":
                middle = minute + rnd.choice([0.7, 2])
                answers.append((start, middle, {"message": f"answer{i}a"}, posted))
                # Together, as the prompt posts them.  With a tick in between, a
                # short first piece can get lost; see TODO.md.
                answers.append((middle, back, {"message": f"answer{i}b"}, posted))
            elif kind == "nested":
                answers.append((start, back, {"message": f"answer{i}a"}, posted))
                answers.append((minute + 1, back - 1, {"message": f"answer{i}b"}, posted + 1))
            else:
                if kind == "from earlier":
                    start = absences[max(0, i - 1)]
                answers.append((start, back + 0.2, {"message": f"answer{i}"}, posted))
        minute = back
    for i in range(rnd.randrange(4)):
        now = rnd.uniform(5, minute)
        if rnd.random() < 0.6:
            end = now - rnd.uniform(0, 10)
            start = max(0.5, end - rnd.uniform(1, 20))
            if start < end:
                args = ("track", _local(start), "-", _local(end), f"hand{i}", ":adjust")
                commands.append((now, args))
        else:
            tags = rnd.choice([(), ("override",), ("override", "~aw")])
            commands.append((now, ("start", _local(now), f"hand{i}", *tags)))
    events = {
        WINDOW: windows,
        AFK: status,
        LID: [(-30, minute, LID_OPEN)],
        PROMPT: sorted(answers, key=lambda a: a[:2]),
    }
    return events, at_keyboard, sorted(commands), minute


@pytest.mark.parametrize("seed", range(SCENARIOS))
def test_answers_change_only_time_away(sync, timew_sandbox, monkeypatch, seed) -> None:
    """Hand-made and work time is the same with answers as without; the answers are there."""
    events, at_keyboard, commands, end = _scenario(seed)
    recorded = []
    for name, answers in (("with", events[PROMPT]), ("without", [])):
        monkeypatch.setenv("TIMEWARRIORDB", str(Path(timew_sandbox) / name))
        sync({**events, PROMPT: answers}, until=end, by_hand=list(commands), ticks=3)
        recorded.append(_database(digits=2))

    def tags(database: list[tuple], minute: float, prefix: str | tuple) -> set[str]:
        found = [t for s, e, t in database if s <= minute and (e is None or minute < e)]
        return {tag for t in found for tag in t if tag.startswith(prefix)}

    def within(spans: list[tuple], minute: float, margin: float) -> bool:
        return any(start + margin < minute < stop - margin for start, stop, *_ in spans)

    # Absences long enough to count, with an answer that live sync had time for:
    # it takes a finished window after both the time covered and the posting
    absences = [(a[1], b[0]) for a, b in itertools.pairwise(at_keyboard) if b[0] - a[1] >= 5]
    answered = [(s, e) for s, e, _, posted in events[PROMPT] if max(e, posted) < end - 3]

    for quarter in range(int(end * 4)):
        minute = quarter / 4
        by_hand, without = (tags(db, minute, "hand") for db in recorded)
        assert by_hand == without, f"hand-made at {minute}"
        answer = tags(recorded[0], minute, "answer")
        if within(at_keyboard, minute, 0.05):
            assert not answer, f"at the keyboard at {minute}"
        if by_hand:
            continue
        # The watchers' edges and those of the ticks differ: up to a minute at
        # either end of an absence may be left as plain afk, or go to the work
        # after it (48 seconds is the most seen, in 300 scenarios).
        if within(absences, minute, 1) and within(answered, minute, 0):
            assert answer, f"answered absence at {minute}"
        # Which window an edge belongs to depends on when sync last switched
        if within(at_keyboard, minute, 2.6):
            work, work_without = (tags(db, minute, ("coding", "terminal")) for db in recorded)
            assert work == work_without, f"work at {minute}"
