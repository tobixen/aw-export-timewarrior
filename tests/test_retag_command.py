"""`aw-export-timewarrior retag`: the retag rules over a time range."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import pytest

from aw_export_timewarrior import retag
from aw_export_timewarrior.cli import main

CONFIG = """
[tags.project]
source_tags = ["aw-export"]
add = ["4OSS"]

[tags.known]
source_tags = ["fixme"]
replace = ["fixed"]
"""


def timew(*args: str) -> str:
    return subprocess.run(["timew", *args], capture_output=True, text=True, check=True).stdout


def tags_by_start() -> dict[str, set[str]]:
    return {i["start"]: set(i.get("tags", [])) for i in json.loads(timew("export"))}


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    return path


@pytest.fixture
def db(timew_sandbox: str, monkeypatch) -> str:
    """Three days with an interval each that a rule applies to, and an untagged one."""
    monkeypatch.setenv("TZ", "UTC")
    timew("track", "2026-01-01T10:00Z", "-", "2026-01-01T11:00Z", "aw-export")
    timew("track", "2026-01-02T10:00Z", "-", "2026-01-02T11:00Z", "aw-export", "manual")
    timew("track", "2026-01-02T12:00Z", "-", "2026-01-02T13:00Z", "fixme", "manual")
    timew("track", "2026-01-02T14:00Z", "-", "2026-01-02T15:00Z")
    timew("track", "2026-01-03T10:00Z", "-", "2026-01-03T11:00Z", "aw-export")
    return timew_sandbox


SEEDED = {
    "20260101T100000Z": {"aw-export"},
    "20260102T100000Z": {"aw-export", "manual"},
    "20260102T120000Z": {"fixme", "manual"},
    "20260102T140000Z": set(),
    "20260103T100000Z": {"aw-export"},
}


def run(config_file: Path, *args: str) -> int:
    return main(["--config", str(config_file), "--log-level", "NONE", "retag", *args])


RANGE = ("--from", "2026-01-02T00:00Z", "--to", "2026-01-03T00:00Z")


def test_applies_the_rules_within_the_range_only(db, config_file, capsys) -> None:
    assert run(config_file, *RANGE) == 0
    assert tags_by_start() == SEEDED | {
        "20260102T100000Z": {"aw-export", "manual", "4OSS"},
        "20260102T120000Z": {"fixed", "manual"},
    }
    out = capsys.readouterr().out
    assert "+4OSS" in out
    assert "+fixed -fixme" in out


def test_tag_narrows_the_selection(db, config_file) -> None:
    """Several --tag must all be present."""
    assert run(config_file, *RANGE, "--tag", "manual", "--tag", "fixme") == 0
    assert tags_by_start() == SEEDED | {"20260102T120000Z": {"fixed", "manual"}}


def test_dry_run_reports_but_changes_nothing(db, config_file, capsys) -> None:
    assert run(config_file, *RANGE, "--dry-run") == 0
    assert tags_by_start() == SEEDED
    out = capsys.readouterr().out
    assert "+4OSS" in out
    assert "+fixed -fixme" in out


def test_interval_starting_at_the_end_is_left_out(db, config_file) -> None:
    """`--day` ends at midnight; what starts right then is the next day's."""
    args = ("--from", "2026-01-02T00:00Z", "--to", "2026-01-03T10:00Z")
    assert run(config_file, *args) == 0
    assert tags_by_start()["20260103T100000Z"] == {"aw-export"}


def test_second_run_has_nothing_to_do(db, config_file, capsys) -> None:
    run(config_file, *RANGE)
    capsys.readouterr()
    assert run(config_file, *RANGE) == 0
    assert "+" not in capsys.readouterr().out


def test_rule_error_exits_nonzero(db, config_file, monkeypatch) -> None:
    real = retag.retag_by_rules

    def rules(tags, cfg=None):
        if "fixme" in tags:
            raise ValueError("broken rule")
        return real(tags, cfg)

    monkeypatch.setattr(retag, "retag_by_rules", rules)
    assert run(config_file, *RANGE) == 1
    assert "4OSS" in tags_by_start()["20260102T100000Z"]


def test_inverted_range_is_refused(db, config_file, capsys) -> None:
    """timew refuses such a range, and the fallback would select the open interval."""
    timew("start", "2026-01-04T10:00Z", "aw-export")
    before = tags_by_start()
    assert run(config_file, "--from", "2026-01-06T00:00Z", "--to", "2026-01-05T00:00Z") == 1
    assert tags_by_start() == before
    assert "--from" in capsys.readouterr().err


def test_untagged_interval_by_id(db, capsys) -> None:
    """retag.py walks any id it is given, tags or not."""
    untagged = next(i["id"] for i in json.loads(timew("export")) if not i.get("tags"))
    assert retag.main([untagged], cfg={"tags": {}}) == 0


def test_intervals_touching_the_range_are_left_out() -> None:
    """Also when get_intervals() had to fall back to an unranged export."""

    def at(hour: int) -> datetime:
        return datetime(2026, 1, 2, hour, tzinfo=UTC)

    tracker = mock.Mock()
    tracker.get_intervals.return_value = [
        {"id": 3, "start": at(9), "end": at(10), "tags": {"a"}},
        {"id": 2, "start": at(10), "end": at(11), "tags": {"a"}},
        {"id": 1, "start": at(11), "end": None, "tags": {"a"}},
    ]
    with (
        mock.patch.object(retag, "TimewTracker", return_value=tracker),
        mock.patch.object(retag, "retag_by_rules", return_value={"a", "x"}),
        mock.patch.object(retag, "main", return_value=0) as walk,
    ):
        retag.retag_range(at(10), at(11))
    assert walk.call_args.args[0] == [(2, "20260102T100000Z")]


def test_help_describes_the_default_range_only(capsys) -> None:
    with pytest.raises(SystemExit):
        main(["retag", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "default: midnight today" in out
    assert "continuous mode" not in out


def test_script_logs_its_use_and_warns(timew_sandbox, tmp_path) -> None:
    """The log tells whether anything still calls retag.py directly."""
    timew("track", "2026-01-01T10:00Z", "-", "2026-01-01T11:00Z", "nosuchtag")
    result = subprocess.run(
        [sys.executable, retag.__file__, "1"],
        env=os.environ
        | {"XDG_DATA_HOME": str(tmp_path / "data"), "XDG_CONFIG_HOME": str(tmp_path / "config")},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "legacy" in result.stderr
    assert "aw-export-timewarrior retag" in result.stderr
    assert "time range" in result.stderr  # the subcommand has no id targets
    log = tmp_path / "data/aw-export-timewarrior/aw-export.json.log"
    lines = log.read_text().splitlines()
    assert len(lines) == 1, lines  # the usage line only, not the run's own records
    assert "retag.py called with ['1']" in lines[0]


def test_script_runs_when_its_usage_log_fails(timew_sandbox, tmp_path) -> None:
    """The usage log is for telemetry: failing to write it must not stop the retagging."""
    timew("track", "2026-01-01T10:00Z", "-", "2026-01-01T11:00Z", "nosuchtag")
    blocked = tmp_path / "data"
    blocked.write_text("a file where the data directory should be")
    result = subprocess.run(
        [sys.executable, retag.__file__, "1"],
        env=os.environ
        | {"XDG_DATA_HOME": str(blocked), "XDG_CONFIG_HOME": str(tmp_path / "config")},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "legacy" in result.stderr
