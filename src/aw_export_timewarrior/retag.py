"""Re-apply the retag rules to timew intervals.

Usage: retag.py [ID[:START]...]

Legacy: use `aw-export-timewarrior retag`, which takes a time range, see
`retag_range`.

Without arguments it walks @START up to (not including) @STOP from the
environment.  Ids are relative and shift up whenever an interval is recorded,
so a caller that read them earlier should pass the interval's start stamp as
well (`12:20260914T120000Z`, timew's own format): the interval is then looked
for at that id and a few above it, and skipped if it is not found.

Only intervals whose tags change are reported, one line each.
"""

import json
import logging
import os
import subprocess
import sys
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from aw_export_timewarrior.main import retag_by_rules
from aw_export_timewarrior.timew_tracker import TimewTracker

logger = logging.getLogger(__name__)

# How far above its given id an interval is looked for: one step for each
# interval recorded between the caller reading the ids and this run.
MAX_ID_SHIFT = 5

Target = int | tuple[int, str]


def parse_targets(args: list[str]) -> list[Target]:
    """`12`, `@12` or `12:20260914T120000Z` → 12 or (12, start)."""
    targets: list[Target] = []
    for arg in args:
        interval_id, _, start = arg.lstrip("@").partition(":")
        targets.append((int(interval_id), start) if start else int(interval_id))
    return targets


def get_interval(interval_id: int) -> dict:
    return json.loads(subprocess.check_output(["timew", "get", f"dom.tracked.{interval_id}.json"]))


def locate(target: Target) -> tuple[int, dict] | None:
    """The current id and data of a target, or None if its start is not found."""
    if isinstance(target, int):
        return target, get_interval(target)
    interval_id, start = target
    for candidate in range(interval_id, interval_id + MAX_ID_SHIFT + 1):
        data = get_interval(candidate)
        if data.get("start") == start:
            return candidate, data
    return None


def changed_by_rules(tags: set[str], cfg: dict[str, Any] | None) -> bool:
    """Whether an interval needs a visit: the rules change its tags, or fail on them."""
    try:
        return retag_by_rules(tags, cfg) != tags
    except Exception:
        return True  # main() runs into the same error, and reports it


def retag_range(
    start: datetime,
    end: datetime,
    tags: Iterable[str] = (),
    cfg: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> int:
    """Re-apply the retag rules to the intervals overlapping a time range.

    Only intervals carrying all of `tags` are considered.  An interval partly
    inside the range is retagged as a whole.  Returns main()'s exit code.
    """
    wanted = set(tags)
    selected = [
        i
        for i in TimewTracker(hide_output=True).get_intervals(start, end)
        # get_intervals() may include intervals merely touching the range
        if i["start"] < end and (i["end"] is None or i["end"] > start) and wanted <= i["tags"]
    ]
    # Looking up an interval by id is slow on a big database, so weed out
    # those the rules leave alone (most of them) first.
    targets: list[Target] = [
        (i["id"], i["start"].strftime("%Y%m%dT%H%M%SZ"))
        for i in selected
        if changed_by_rules(i["tags"], cfg)
    ]
    print(f"{len(selected)} interval(s) selected, {len(targets)} to retag", file=sys.stderr)
    return main(targets, cfg=cfg, dry_run=dry_run)


def main(
    targets: Iterable[Target], cfg: dict[str, Any] | None = None, dry_run: bool = False
) -> int:
    """Re-apply the retag rules to the given timew intervals.

    With `dry_run` the changes are printed, but not made.

    Returns 1 if any interval could not be found or written, or the rules
    failed on it.
    The rest are still walked, but the caller has to be able to tell the run
    was incomplete.
    """
    # hide_output: this prints its own line per change, and a batch has no
    # use for the per-command undo message or the grace period behind it.
    tracker = TimewTracker(hide_output=True)
    failures = 0
    for target in targets:
        found = locate(target)
        if found is None:
            print(f"@{target[0]}: no interval starting {target[1]} at or just above it, skipped")
            failures += 1
            continue
        i, timew_data = found
        source_tags = set(timew_data.get("tags", []))
        try:
            new_tags = retag_by_rules(source_tags, cfg)
        except Exception as e:
            logger.warning("Failed to apply retag rules to %s: %s", source_tags, e)
            print(f"@{i}: error retagging {sorted(source_tags)}: {e}")
            failures += 1
            continue

        if new_tags != source_tags:
            changes = [f"+{t}" for t in sorted(new_tags - source_tags)]
            changes += [f"-{t}" for t in sorted(source_tags - new_tags)]
            print(f"@{i}: {' '.join(changes)}")
            if dry_run:
                continue
            try:
                tracker.retag_interval_by_id(i, new_tags)
            except RuntimeError as e:
                print(f"@{i}: {e}")
                failures += 1
    if failures:
        print(f"{failures} interval(s) could not be retagged.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    from aw_export_timewarrior.output import get_default_log_file, setup_logging

    # The exporter's own log, so that it can be checked whether anything still calls this.
    # Only this one line goes there, and a log that can't be written stops nothing.
    try:
        setup_logging(
            json_format=True,
            log_level=logging.WARNING,
            log_file=str(get_default_log_file(json=True)),
        )
        logger.warning(
            "retag.py called with %s, START=%s STOP=%s",
            sys.argv[1:],
            os.environ.get("START"),
            os.environ.get("STOP"),
        )
    except OSError as e:
        print(f"retag.py: could not log its use: {e}", file=sys.stderr)
    print(
        "retag.py is legacy and may be removed: `aw-export-timewarrior retag` covers the"
        " time range use, but takes no interval ids yet",
        file=sys.stderr,
    )
    if len(sys.argv) > 1:
        targets: Iterable[Target] = parse_targets(sys.argv[1:])
    else:
        targets = range(int(os.environ.get("START", 1)), int(os.environ.get("STOP", 1150)))
    sys.exit(main(targets))
