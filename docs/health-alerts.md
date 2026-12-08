# Health alert playbook

What to do when `health_alerts.py` pushes a line. Every alert line ends with
`[playbook N]`: the section below for that check family. What each check
measures, and its thresholds, is in the "What is checked" table of
[health.md](health.md#what-is-checked); this page is only the response.

First, for any alert: look at the platform's latest `sync_log` rows (the
`last_sync_status` MCP tool, or
`SELECT * FROM sync_log WHERE platform='<name>' ORDER BY started_at DESC LIMIT 5`).
The message column usually names the failing request or report. Then read the
platform's own `docs/<platform>.md` Traps section before re-running anything.

## 1. `sync_log`

The table is missing or empty, so nothing has ever logged. On a new install,
run one connector (`python run_sync.py --only <one>`) and re-check. On an
install that used to log, check `WAREHOUSE_DB` points at the right file: a
health check aimed at a fresh, empty database reads exactly like this.

## 2. `sync_status:<platform>`

The latest run is `error`, a `degraded` run outlived the escalation clock, or
no run happened inside the platform's limit.

- **`error`**: read the message, fix the cause (expired token, missing scope,
  changed API field), re-run that one connector with a short window.
  Credentials: the platform page's Setup section and `env_check.py`.
- **`degraded` past the clock**: an upstream pause (exit 75) or partial pull has
  stood too long. The platform page says what its `degraded` means; often a
  queued report or a rate limit that a later run clears on its own. If it has
  not, that is the bug.
- **no run in N days**: the scheduler stopped (reboot, disabled task, machine
  asleep) or the step was dropped from `pipeline.json`. Check the task first;
  then catch up with a window that covers the gap. A snapshot-only feed cannot
  recover the missed days (AGENTS.md, data rule 3).
- **scheduled job never ran**: the task was never registered, or the job does
  not log. If it was declared ahead of its first run, give it `logging_since`.
- **blocked** (a `blocked_prefix` job): a guardrail stopped it and a person has
  to clear it. The job's own message names what.

## 3. `freshness:<name>`

The newest date in a table is older than its limit, even if the runs say `ok`.
A run that succeeds but writes nothing new is the usual cause: a wrong
account/property id, a date window that ends too early, or a platform that
stopped publishing. Compare the newest date with the newest `sync_log` row. If
the store is genuinely quiet (low-volume orders), raise `max_age_days` for that
spec in `health.json` instead of ignoring the line.

## 4. `volume:<platform>`

Several successful runs in a row wrote 0 rows. The request works but no data
arrives: check the window, the ids, and whether a filter now excludes
everything. If zero is genuinely correct for a while, remove the platform from
`volume` in `health.json`.

## 5. `auto_volume:<platform>`

A platform that usually writes rows has written none for its last few runs,
under any status. Same first steps as section 4. If the feed is legitimately
seasonal or retired, add `auto_volume:<platform>` to `disable`.

## 6. `snapshot_gaps:<name>` (WARN)

Days missing from a current-state snapshot table. Those days are gone for good:
note them, and find out why the daily run skipped (section 2) so it does not
continue.

## 7. `historical_gaps:<name>` (WARN)

Missing days inside a daily series. Re-pull the window with the connector's
date flags. If the platform confirms there was no data that day, list the date
under `verified_empty_dates`.

## 8. `backup_zip`

The weekly compressed backup has not verified in over a week. Check
`backup_db.py`'s latest `warehouse_backup` row and free disk space
(`disk_probe.py`); see [operations.md](operations.md). If you turned zips off,
add `backup_zip` to `disable`.
