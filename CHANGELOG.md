# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

This software has been in use for quite a while now, so I think it's about time to declare it "stable" and release v1.0.0.

During the last few days I've done a full code review utilizing Claude Fable - it found multiple potential bugs.  I've also gotten AI assistance on fixing up all of the code review findings, including quite a bit of code refactoring, clean up, deduplicating and performance fixups.

(Changelog entries for v1.0.0 and v1.0.1 have been skipped - a broken test was found only when running tests on GitHub, and it was found that the auto-publish hook pushed things to pypi despite the test failure)

### Added
- A locked screen counts as AFK, like a closed lid, when aw-watcher-lid records it (its `lock_state` field, new in aw-watcher-lid after v0.1.2).
- `retag` subcommand: re-apply the `[tags.*]` rules to the intervals TimeWarrior has in a time range, e.g. `aw-export-timewarrior retag --from 2026-12-01 --to 2026-12-08 --tag caldav --dry-run`.
- Systemd service: a desktop notification (`misc/aw-export-timewarrior-notify.service`, via `OnFailure=`) when the exporter fails, and restart backoff from 30s to 10min.  A config typo previously left the service silently crash-looping.
- `[lists]` config section for reusable named lists, referenced as `@name` in list fields (`tags`, `app_names`, `source_tags`, ...) and in regexp fields (`url_regexp`, `title_regexp`, `path_regexp`, ...), where a reference expands to a non-capturing alternation `(?:item1|item2|...)`. Supersedes `[app_groups]`, which remains as an alias.
- `report --min-duration SECONDS`: filter out events shorter than the given duration (e.g. `--min-duration 2` hides sub-2-second window flickers)
- `--stop` as an alias for `--to`/`--until`/`--end` when giving the end of a time range.
- `validate` now warns when an exclusive group and a `[tags.*]` rule contradict each other, i.e. when the group forbids a combination the rule produces from a single source tag. Such a rule can never take effect: an `add` is silently dropped, and a `replace` raises instead.
- `pane_title` as a matcher in `[rules.tmux.*]`, alongside `session`, `window`, `command` and `path`. The tmux pane title is where e.g. Claude Code puts the session topic, which is often the only place the subject of the work appears; capture groups from it feed the `$1`, `$2`, ... substitutions like the other matchers.
- The git branch recorded by aw-watcher-tmux (`git_branch`) and aw-watcher-emacs (`branch`) is added as a `branch:<name>` tag whenever a tmux or editor rule matches, so `[tags.*]` rules can map branches onto projects or issues. The watchers' `unknown` placeholder is ignored. Intervals exported before this change lack the tag, so `diff` shows them as differing and `diff --apply` over those days adds it.

### Fixed
- The sync daemon now records an afk-prompt answer also when no watcher noticed that you were away, e.g. with the laptop suspended and the lid watcher taking the lid for open, and when the answer comes only after the daemon has recorded that time as something else (up to a day later).  An answer leaves alone keyboard input of 90 seconds or more (`min_recording_interval`; shorter input within an answer is overwritten), as well as intervals you entered by hand and any tagged `override`, and is recorded around them.  Answers from before the daemon was started are still left to `diff`.
- Fix an afk-prompt answer covering the work between two absences, in `sync` and `diff`, when the first absence was too short to count as AFK.
- Fix the sync daemon misplacing intervals, or stopping, in the hour that is repeated when daylight saving time ends.
- The sync daemon no longer starts an afk-prompt answer half an hour before you came back when the absence was longer than that; it now starts where the absence does.  The rest used to stay plain `afk`.
- The sync daemon no longer logs `No window events found. Is aw-watcher-window running?` (or that window events are stale) every five minutes while you are away from the keyboard, when the window watcher rightly reports nothing.
- The AFK interval (an afk-prompt answer's tags, or plain `afk`) now ends when you come back to the keyboard, also when the first few minutes back are spent in windows no rule matches.  What follows, `UNKNOWN` or a task, now starts at your return.  The AFK interval used to run on into that time, for several minutes.
- `diff --show-commands`/`--apply` no longer suggests an interval ending before it starts, or one under a second long, which rounds to an empty one; `timew track` refused them, stopping `--apply` half way.
- Fix `diff --apply` (and the sync daemon) going back in time when an afk-prompt answer reached a few seconds into the next AFK period, answered in turn with a split of its own.  The answers of both splits were ordered by their position within their split, so a bedtime from the second split came before the first split's tea, and `timew track` refused the suggested interval with `The end of a date range must be after the start`.  Answers are now taken in order of time, and one already exported with the earlier period is not exported again; the rest of the next period no longer takes its tags.
- An afk-prompt answer now ends where the answer says it ends.  Only its start time was used, so with a night answered as bedtime plus a six-minute tea break, the tea ran on until the next activity and took the whole suspend that followed with it.  The time after an answer that no answer covers is now exported as plain `afk`.
- The sync daemon no longer logs `ASSERTION FAILED: last_activity_run_time ...` when an interval it did not choose by itself — opened on returning from AFK, an UNKNOWN fill, or the first after a hand-made interval — is replaced sooner than `min_recording_interval`.
- Fix the sync daemon counting a window's time twice once it went from ongoing to finished, and counting the two-minute idle countdown before an AFK period as activity when no export came in between.  This skewed which tags got exported, and logged `ASSERTION FAILED: tracked_gap ... < known_events_time` a couple of times a day.
- Fix `diff` over a day leaving a night's AFK period as a bare `afk` interval, without its afk-prompt answer, when the period started before midnight.  The range is now widened to whole AFK periods (lid-closed and suspend periods included), active sessions and afk-prompt answers crossing its edges, so `diff --apply` can also retag intervals just outside the requested day.  `sync --from/--to` starting in the middle of an AFK period now records it as well, from the start of the range.
- Fix captured `timew start`/`stop` timestamps recorded in UTC (`Z` suffix) being shifted by your local UTC offset, placing those intervals at the wrong time of day.
- Fix the ~2-minute idle-timeout countdown being credited to the previously tracked tag instead of being left as afk/away time.
- Fix the currently in-progress event being double-counted when it spans an export boundary, which could distort the known-vs-unknown time accounting during sync.
- Fix `report --show-exports` always printing `Total exports: 0`; it now shows the real number of exports.
- Fix failed `timew` commands (e.g. a database lock or a hook rejection) being silently ignored, which let internal tracking drift out of sync with what TimeWarrior actually recorded; such failures now raise an error instead.
- Fix the sync daemon crash-looping when a new interval has to start inside already-recorded history — e.g. resuming from suspend, where the bedtime/boot-gap AFK event's true start precedes the current open interval. `timew start` refuses such a start ("You cannot overlap intervals"), which combined with the fail-loud change above killed the daemon on every restart. Live `timew start` now uses the `:adjust` hint to clip the overlap. Because `:adjust` on `start` overwrites *every* interval from the start time to now regardless of tags, two safeguards come with it: the exporter refuses to start where that would destroy a hand-entered (non-`~aw`) interval, and where already-exported history follows the new start it fills only the gap (the bounded `timew track` form) instead of deleting that history. A currently *ongoing* manual interval (a plain `timew start sometag`) may still be **stopped** — when the exporter's new start falls inside it, `:adjust` merely clips it and the manual entry survives — but a *closed* historic interval, or an ongoing one the new start lands at or before, is protected. A refusal is now logged and the affected block skipped, rather than exiting: the offending interval survives a restart, so exiting could only crash-loop.
- Fix `diff --apply` and `retag.py` exiting 0 when some of their writes to TimeWarrior failed. `diff --apply` printed a failed fix command and moved on; `retag.py` did the same when the retag rules raised on an interval. Both still work through the rest, but now exit 1, so a script driving them can tell the run was incomplete. `retag.py` also no longer stops at a failed write or crashes on an interval without tags.
- Fix global flags being rejected when running with no subcommand — e.g. `aw-export-timewarrior --log-level DEBUG` errored out instead of running `sync`.
- Fix tags removed by hand from the open interval being put back on every tick by the `[tags.*]` rules, e.g. `timew untag ~css_class:blinking` to silence a blinking status bar. The rules now only run again when the interval gains tags (e.g. `timew tag @1 ...`, which may also bring a dismissed tag back); a restart of the sync daemon re-applies them once. Changing the interval during the grace period after a retag also no longer crashes the sync daemon.
- Fix `main()` (the CLI entry point, e.g. when called programmatically with an explicit empty argument list) falling back to the host process's `sys.argv` instead of running with defaults, since it couldn't distinguish "no arguments given" from "use the default arguments".
- Fix `--config FILE` being silently reset to the default whenever it was given before a subcommand (e.g. `--config x.toml diff ...`): the `diff` subcommand redefined `--config` under the same name as the global option, and argparse's per-subcommand default always overwrote the already-parsed global value.
- Fix `diff --hide-report` being silently ignored.
- Fix `min_lid_duration` being silently ignored when set under `[tuning]` (its documented location).
- Fix a laptop-lid boot-gap wiping out a whole day of activity: a bedtime boot-gap can span 24+ hours and was treated as away-time for the entire day. It is now clipped to the first real AFK event, after which normal activity tracking resumes.
- Fix activity blocks entered via ask-away (e.g. a tea break) being invisible to TimeWarrior when they happened while already in an away state; `diff` also left existing `~aw` blocks untouched in this case.
- Fix split ask-away events being exported twice, producing duplicate intervals and sometimes causing the following work events to be mistagged as UNKNOWN.
- Fix tmux tag matching for 0-second window events that occur just before tmux activity begins (matching now looks forward as well as backward).
- Fix a terminal window running tmux losing all `[rules.app.*]` matching when no `[rules.tmux.*]` rule matched: the window title, usually the most informative thing available, was never looked at, which was the single largest source of unmatched events. Such events now fall through to the app rules, and the "Unhandled tmux event" warning is only logged when nothing matches at all.
- Fix flatpak Chromium not being recognized as a browser, so its visited URLs never showed up as tags in `sync` or `report`.
- Fix a terminal window not running tmux picking up tmux tags from another terminal that was running tmux, mistagging the focused window.
- Fix `diff` crashing when an existing TimeWarrior interval carried tags that violate an exclusive-group rule; it now warns and keeps the original tags.
- Fix `diff` dropping the last interval of a time range when it was still open at the range end, and being too quick to mark activity as UNKNOWN.
- Fix `diff --apply` truncating or splitting a currently-running (open) TimeWarrior interval, which it had wrongly treated as missing.
- Fix `diff --apply` never converging for intervals carrying a multi-word tag (e.g. the default `personal communication`), which was being torn into separate tags.
- Fix retag rules that remove or replace tags having no effect — only tag additions were applied.
- Fix `sync` crashing shortly after a `timew stop` when nothing was being tracked but its internal state was still "away".
- Fix editor sub-events being missed for emacs: `activity-watch-mode` pulses on a timer rather than emitting on buffer switch, so its event can start well after the window event it belongs to (observed 39s-82s late), past the 15s lookahead used to match sub-events to window events. emacs now gets a widened 90s lookahead; other editors (vi/vim, which emit on every keystroke) are unaffected.
- Fix emacs window events being tagged from the wrong file. A sub-event found by the widened lookahead does not overlap the window event, so nothing tied the two together and the longest candidate won — often a same-named file from an unrelated project, which is how a `4OSS` interval ended up tagged as customer work. Such a match is now accepted only if the sub-event's file basename is the buffer named in the window title. Sub-events that genuinely overlap the window event are trusted as before, since a buffer name is not always a file basename.
- Fix emacs window events having no file at all where `activity-watch-mode` had gone quiet — it reports nothing while a buffer is only being read, and gaps of tens of minutes are normal. When the widened lookahead finds nothing, the sub-event immediately before (or after) the window event is now used instead, reaching up to 30 minutes, again only if its file matches the buffer name and only if no sub-event for another file lies in between. Over three weeks of the author's data this filled in 295 previously unmatched events and corrected the file on 314 more.

### Changed
- The log file is rotated at 50 MB and five gzipped copies are kept (via the new dependency `concurrent-log-handler`, so the sync daemon and a concurrent `diff` can share it safely).  It used to grow without bound; if yours is large, move it aside before upgrading, or the first rotation compresses it in one go and stalls the exporter meanwhile.
- Warnings the sync daemon repeated on every tick are logged once per process: "Skipping long event" once per event, "Excluding expanding tag rule" once per rule and tag set, "Unhandled tmux/browser/editor event" once per window and sub-event.
- **Breaking:** `--config FILE` must now be given before the subcommand (e.g. `--config FILE sync`, not `sync --config FILE`), like every other global flag. `diff --config FILE` (config placed after the subcommand) happened to work before as a side effect of the bug fixed above, and will now error with "unrecognized arguments" instead.
- The 10 s undo grace period after each `timew` command now defaults to zero when stdout is not a terminal (systemd, timers, pipes), where nobody can read the undo message.  `AW2TW_GRACE_TIME` still overrides it.
- `retag.py` takes interval ids as arguments (`retag.py 12 15`), falling back to the `START`/`STOP` range.  An id may carry the interval's start (`12:20260914T120000Z`): ids shift whenever an interval is recorded, and the interval is then looked for a few ids up rather than retagging whatever took its place.  It prints one line per interval it changes (`@186: +e24 -UNKNOWN`) and nothing for the rest, and never waits out the grace period.  Running it is now legacy: it logs its use and prints a warning, use the `retag` subcommand instead.

### Performance
- `diff`, `report`, `analyze` and time-bounded `sync` are dramatically faster on historical ranges: each range is now fetched and processed once instead of being repeatedly re-fetched and re-processed. A 3-hour `diff` that previously took ~12 s now completes in under 1 s.
- Reading TimeWarrior intervals now queries only the requested date range instead of exporting the entire database, so commands stay fast as your TimeWarrior history grows (automatically falls back on older `timew` versions).
- Continuous `sync` mode no longer re-fetches all events on every tick, cutting its steady-state load on the ActivityWatch server from ~20% CPU to near-idle.
- Recording a new interval no longer exports a week of TimeWarrior history to check what it would overwrite: when the interval being tracked already started before the new one, that check needs nothing but the current tracking state. A `sync` catching up over many hours makes that check once per activity block, and each one is now a single cheap `timew` query instead of a week-long export.
- Scripted/bulk commands with hidden output no longer wait out the 10 s undo grace period, speeding up operations like bulk retagging.

## [0.6.5] - 2026-01-27

### Fixed
- Fix version 0.0.0 in published packages: move version to `[tool.poetry]` and use `dynamic = ["version"]` in `[project]` for poetry-dynamic-versioning PEP 621 compatibility

## [0.6.4] - 2026-01-27

### Fixed
- Fix CI publish workflow to use PEP 517 build with debug output (matches working plann/caldav-server-tester setup)
- Update poetry-core requirement to >=2.0.0 for compatibility with poetry-dynamic-versioning

## [0.6.3] - 2026-01-27

### Fixed
- Fix CI publish workflow to use snok/install-poetry action with poetry build (matches working aw-watcher-lid setup)

## [0.6.2] - 2026-01-27

### Fixed
- Fix CI publish workflow to use PEP 517 build (python -m build)

## [0.6.1] - 2026-01-27

### Fixed
- Fix CI publish workflow to install poetry-dynamic-versioning as plugin

## [0.6.0] - 2026-01-27

### Added
- Add warning when aw-watcher-window is not running or has stale events (helps diagnose "stuck" sync)
- Add "Waiting for new events..." message during sync sleep periods for better user feedback
- Add `UNHANDLED` result type to track events with specialized context (browser/editor/terminal) but no matching rules

### Fixed
- Fix `analyze` command undercounting unmatched events - now includes events where specialized watchers found data but no rules matched (e.g., Emacs files without editor rules)
- Fix editor file paths not showing in `report` output (was calling wrong method)

## [0.5.0] - 2026-01-12

### Added
- Add Makefile with targets for install, test, lint, format, and service management
- Add systemd user service file (`misc/aw-export-timewarrior.service`) for continuous sync mode
- Add comprehensive test coverage for tag_extractor.py (79% → 99%) and time_tracker.py (83% → 92%)

### Changed
- Rename aw-watcher-ask-away support to aw-watcher-afk-prompt (the project was forked and renamed)
- New bucket name `aw-watcher-afk-prompt` is checked first, with fallback to legacy `aw-watcher-ask-away`
- Update README with installation from source instructions and systemd service setup

## [0.4.1] - 2026-01-11

### Added
- Add configuration validation with comprehensive checks for all config sections
- Add `validate` CLI subcommand for explicit config validation
- Add retag rules application to manually edited TimeWarrior intervals in diff mode

### Changed
- Standardize config terminology: `tags` preferred over `timew_tags`, `add` preferred over `prepend`
- Legacy config keys (`timew_tags`, `prepend`) still supported for backward compatibility
- Config is now automatically validated on load with warnings/errors logged

### Fixed
- Fix CI tests failing when TimeWarrior is not installed - tests now skip gracefully
- Fix timezone-dependent test assertion in diff delete ordering test

## [0.3.0] - 2026-01-10

### Added
- Add `--format=ndjson` option for newline-delimited JSON output (one object per line)

### Fixed
- Fix `--format=json` to output a valid JSON array instead of NDJSON
- Fix diagnostic output (DRY RUN messages, "Processing time range") going to stdout - now goes to stderr for clean JSON output that can be piped to jq
- Fix `accumulator_before` in export records showing post-stickyness values - now shows pre-stickyness values for accurate visibility into what triggered the export
- Fix `_should_export_accumulator()` returning `should_export=True` with empty tags when exclusive tag conflicts eliminated all tags above threshold

## [0.2.0] - 2026-01-10

### Added
- Add GitHub Actions CI workflow (lint + test)
- Add GitHub Actions publish workflow for PyPI releases

### Changed
- Modernize pyproject.toml with full project metadata (description, license, classifiers, URLs)
- Use poetry-dynamic-versioning for automatic version from git tags
- Replace `toml` dependency with built-in `tomllib` (Python 3.11+)
- Streamline README with links to detailed documentation

## [0.1.0] - 2026-01-10

### Added
- Add support for aw-watcher-afk-prompt integration (formerly aw-watcher-ask-away) - user-entered messages during AFK periods now appear as tags
- Add overlap-based matching for afk-prompt events (handles timestamp/duration mismatches)
- Add automatic tag extraction from afk-prompt messages (multi-word messages split into tags)
- Add `--show-exports` option to report command showing export decisions with timestamps and accumulator state
- Add `--show-rule` option to report command showing which rule matched each event
- Add three-line export display: [EXPORT START], [EXPORT DECISION], [EXPORT END] for better visibility
- Add tracking algorithm documentation (docs/TRACKING_ALGORITHM.md)
- Add aw-watcher-tmux support with configurable tag extraction rules

### Fixed
- Fix interval touching-point false matches in overlap detection by using `<` instead of `<=`
- Remove `timew delete` commands to maintain continuous tracking without gaps - extra intervals are preserved and boundaries adjusted using `:adjust` flag
- Fix crash when `--apply` encounters empty command list (only comments/extra intervals)
- Disable old timestamp check in batch/diff mode to prevent spurious "skipping event" warnings for legitimate events within requested time range
- Fix assertion error in batch/diff mode when internal AFK state diverges from TimeWarrior state - normal when processing historical events
- Fix assertion error in batch/diff mode when last_activity_run_time is less than min_recording_interval - normal when processing historical events
- Fix diff comparison incorrectly marking previously synced intervals (with ~aw tag) as "extra" - now correctly identified as "previously_synced"
- Fix diff mode not applying recursive tag rules to suggested tags - commands now properly expand tags (e.g., "food" → "food", "4BREAK")
- Fix diff comparison not applying recursive tag rules to TimeWarrior tags - manually-entered tags now recognized as matching when they expand to same set
- Fix diff mode not detecting gaps in TimeWarrior coverage - now detects when suggested intervals are only partially covered and generates track commands to fill gaps (minimum 1 second to avoid timestamp precision issues)
- Fix diff mode convergence issues - now uses only `timew track :adjust` for all changes instead of `timew retag`, preventing multiple commands on same interval and ensuring stable convergence after first application
- Fix transport block ignoring active window usage when laptop resumed from suspend
- Fix analyze command not showing rapid activity in same app (e.g., quickly flipping through images)
- Fix oss-contrib over-tagging due to trailing pipe in regex config
- Fix report command getting stuck on recent events - now passes retry=0 to avoid sleeping

### Changed
- Diff mode now always runs in dry-run mode, use `--apply` flag to execute changes
- Add warning when using sync mode with historical data, recommending diff mode instead
- Extra intervals (in TimeWarrior but not ActivityWatch) are now preserved instead of deleted, with informational comments in output
