"""Notify on a CHANGE in warehouse health -- never on the standing state.

    python health_alerts.py              # diff, record, push if anything is new
    python health_alerts.py --dry-run    # print the decision; record and send nothing
    python health_alerts.py --force      # push the full current state once

`warehouse_health.py` decides what is wrong. This decides what is NEW, because
those are different questions and conflating them is what breaks an alarm: a
scheduler's "last result" is not a monitoring system, and a daily message that
always says something is wrong stops being read within a couple of weeks.

So this pushes ONLY:

  * an ERROR or DEGRADED check that was not there last run
  * an escalation -- a check whose severity went UP (the aging DEGRADED
    condition that has now become an ERROR is the case that matters)
  * a recovery, which is what keeps the channel worth reading
  * a weekly digest of what is STILL wrong -- standing ERRORs first, then
    standing DEGRADED conditions -- so neither fades out of view without
    being mentioned every morning. Without the ERRORs in it, an error was
    announced exactly once: miss that one message and it never came up again
    for as long as it stayed broken.

Silence is the expected output on a healthy day, and equally on a day when the
same known conditions are still true. That silence is the signal.

A brand-new WARN is recorded but not pushed: warnings describe historical
data-quality drift (gaps in old data) and are not worth waking anyone for.
They still appear in warehouse_health's own report.

SAME MODEL AS THE HEALTH REPORT: this imports `collect_issues` rather than
re-deriving anything, so the two surfaces can never disagree about whether the
warehouse is healthy.

STATE LIVES IN THE WAREHOUSE (`health_state` table, one row per open check)
and is written BEFORE the push. A chat outage must not lose the record,
because the record is what suppresses tomorrow's duplicate; re-running after a
failed push is then safe and silent.

DELIVERY goes through `warehouse/notify.py` to the destination named by
`--dest` (default `warehouse_health`), i.e. whichever of these env vars are
set: WAREHOUSE_HEALTH_SLACK_WEBHOOK, WAREHOUSE_HEALTH_GCHAT_WEBHOOK,
WAREHOUSE_HEALTH_EMAIL_TO (+ the global SMTP_* settings for email). None set
still records and prints the change, but the run logs `degraded` ("NOT
DELIVERED"), on quiet days too: an alarm whose destination reaches no one must
not report `ok`, and an `ok` on every quiet day would reset the escalation
clock so the condition could never age into an ERROR. A failed push is
`degraded` as well.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import NamedTuple, Sequence

import warehouse_health as wh
from warehouse import db, notify

SYNC_PLATFORM = "health_alerts"
DEFAULT_DEST = "warehouse_health"

# Standing ERROR and DEGRADED conditions are re-announced on this weekday
# (0=Monday) so an unfixed failure or a long upstream pause cannot fade out of
# view entirely. On any other day they are recorded silently. -1 disables the
# digest.
DIGEST_WEEKDAY = 0

# An unfixed ERROR is repeated every this-many days until it clears. It is
# waiting on a person, and a weekly reminder lets an outage run a week between
# mentions. 0 restores the older behaviour: standing ERRORs only in the digest.
ERROR_REPEAT_DAYS = 1

DDL = """
CREATE TABLE IF NOT EXISTS health_state (
    check_name  TEXT NOT NULL PRIMARY KEY,
    severity    TEXT NOT NULL,
    message     TEXT,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    notified_on TEXT
);
"""


def load_state(conn: sqlite3.Connection) -> dict[str, dict]:
    return {
        row[0]: {"severity": row[1], "message": row[2], "first_seen": row[3],
                 "last_seen": row[4], "notified_on": row[5]}
        for row in conn.execute(
            "SELECT check_name, severity, message, first_seen, last_seen, "
            "notified_on FROM health_state")
    }


def classify(issues: Sequence[wh.Issue],
             previous: dict[str, dict]) -> dict[str, list]:
    """Split the current issue set into new / escalated / resolved / standing.

    A check is NEW when it was absent before, ESCALATED when it was present at
    a LOWER severity -- which is why severity is compared rather than mere
    presence.
    """
    current = {issue.check: issue for issue in issues}
    new: list = []
    escalated: list = []
    standing: list = []
    for check, issue in current.items():
        before = previous.get(check)
        if before is None:
            (standing if issue.severity == wh.WARN else new).append(issue)
            continue
        was = wh.SEVERITY_RANK.get(before["severity"], 0)
        now = wh.SEVERITY_RANK.get(issue.severity, 0)
        if now > was:
            escalated.append((issue, before["severity"], before["first_seen"]))
        else:
            standing.append(issue)

    # A check missing from the current set has recovered. Only worth saying
    # if it was announced before or had reached ERROR -- a WARN that quietly
    # came and went never needs a "recovered" line.
    resolved = [
        (check, before) for check, before in previous.items()
        if check not in current
        and (before["notified_on"] or before["severity"] == wh.ERROR)
    ]
    return {"new": new, "escalated": escalated, "resolved": resolved,
            "standing": standing}


HERE = Path(__file__).resolve().parent

# Every alert line names the section of the playbook that says what to do
# about it, so whoever reads the notification can act without asking. Keyed
# by check family (the text before the first ":"). Add a check family to
# warehouse_health.py and you add its section here and in the playbook;
# tests/test_health_alerts.py fails on a family with no entry.
PLAYBOOK = "docs/health-alerts.md"
PLAYBOOK_SECTIONS = {
    "sync_log": "1",
    "sync_status": "2",
    "freshness": "3",
    "volume": "4",
    "auto_volume": "5",
    "snapshot_gaps": "6",
    "historical_gaps": "7",
    "backup_zip": "8",
}
# A specific check that needs its own section beats its family's. Empty by
# default: {"sync_status:weekly_replen": "9"} if you add one to your playbook.
PLAYBOOK_CHECKS: dict[str, str] = {}


def playbook_ref(check: str) -> str:
    """' [playbook 5]' for a check name, or '' for an unknown family."""
    section = PLAYBOOK_CHECKS.get(check) or PLAYBOOK_SECTIONS.get(check.split(":", 1)[0])
    return f" [playbook {section}]" if section else ""


def _age(first_seen: str, today: date) -> str:
    seen = wh._date_value(first_seen)
    if seen is None:
        return ""
    days = (today - seen).days
    return " (first seen today)" if days <= 0 else f" (standing {days}d)"


def build_message(buckets: dict[str, list], today: date, digest: bool,
                  previous: dict[str, dict] | None = None,
                  error_repeat_days: int = ERROR_REPEAT_DAYS) -> str | None:
    """Render only what changed -- plus, when `digest` is set, what is still
    standing. Returns None when there is nothing to say.

    `previous` (the stored state) is read only by the digest: first_seen says
    how long a check has stood, notified_on whether it was already pushed today.
    """
    previous = previous or {}
    lines: list[str] = []
    if buckets["new"]:
        lines.append("*NEW*")
        for issue in buckets["new"]:
            lines.append(f"- [{issue.severity}] {issue.check}: {issue.message}"
                         f"{playbook_ref(issue.check)}")
    if buckets["escalated"]:
        lines.append("*ESCALATED - a tolerated condition has aged out*")
        for issue, was, first_seen in buckets["escalated"]:
            lines.append(f"- [{was} -> {issue.severity}] {issue.check}: "
                         f"{issue.message}{_age(first_seen, today)}"
                         f"{playbook_ref(issue.check)}")
    if buckets["resolved"]:
        lines.append("*RECOVERED*")
        for check, before in buckets["resolved"]:
            lines.append(f"- {check} (was {before['severity']})")
    # Nothing twice in one message (--force puts everything under NEW), and
    # nothing twice in one day: a check already pushed today is not standing
    # news yet, so a job that runs several times a day repeats nothing.
    said = {i.check for i in buckets["new"]}
    stamp = today.isoformat()
    standing = [
        i for i in buckets["standing"] if i.check not in said
        and (previous.get(i.check) or {}).get("notified_on") != stamp]

    def since(issue) -> str:
        before = previous.get(issue.check)
        return _age(before["first_seen"], today) if before else ""

    def due(issue) -> bool:
        if digest:
            return True
        if error_repeat_days <= 0:
            return False
        last = wh._date_value((previous.get(issue.check) or {}).get("notified_on"))
        return last is None or (today - last).days >= error_repeat_days

    # An unfixed ERROR is repeated every `error_repeat_days`, not only on the
    # digest day. DEGRADED is tolerated by definition and has its own
    # escalation clock, so it keeps the weekly digest.
    failing = [i for i in standing if i.severity == wh.ERROR and due(i)]
    if failing:
        lines.append("*Still failing - not fixed yet*")
        for issue in failing:
            lines.append(f"- {issue.check}: {issue.message}{since(issue)}"
                         f"{playbook_ref(issue.check)}")
    if digest:
        held = [i for i in standing if i.severity == wh.DEGRADED]
        if held:
            lines.append("*Still degraded, tolerated for now*")
            for issue in held:
                lines.append(f"- {issue.check}: {issue.message}"
                             f"{playbook_ref(issue.check)}")
    if not lines:
        return None
    lines.append(f"What each line means and what to do: {PLAYBOOK}, "
                 "at the section in [playbook ...].")
    return f"*Warehouse health - {today.isoformat()}*\n" + "\n".join(lines)


def save_state(conn: sqlite3.Connection, issues: Sequence[wh.Issue],
               previous: dict[str, dict], today: date, notified: bool) -> None:
    stamp = today.isoformat()
    current = {issue.check: issue for issue in issues}
    with conn:
        # A recovered check LEAVES the table, so a later recurrence is
        # genuinely NEW again and gets announced, rather than silently
        # matching a stale row and never being mentioned.
        for check in previous:
            if check not in current:
                conn.execute("DELETE FROM health_state WHERE check_name=?",
                             (check,))
        for check, issue in current.items():
            before = previous.get(check)
            notified_on = stamp if notified else (
                before["notified_on"] if before else None)
            conn.execute(
                "INSERT OR REPLACE INTO health_state "
                "(check_name, severity, message, first_seen, last_seen, "
                " notified_on) VALUES (?, ?, ?, ?, ?, ?)",
                (check, issue.severity, (issue.message or "")[:500],
                 before["first_seen"] if before else stamp, stamp,
                 notified_on),
            )


def undeliverable(dest: str) -> str | None:
    """Why nothing can reach a person through `dest`, or None when it can.

    notify.send() treats a destination with no target as a quiet no-op, which
    is right for a report's side notification and wrong for the alarm itself:
    an alarm wired to nothing would otherwise log `ok` on every run.
    """
    if notify._targets(dest):
        return None
    prefix = dest.upper()
    return (f"dest {dest!r} has no target ({prefix}_SLACK_WEBHOOK, "
            f"{prefix}_GCHAT_WEBHOOK and {prefix}_EMAIL_TO are all unset)")


def run_outcome(note: str, unreachable: str | None,
                push_error: str | None = None) -> tuple[str, str]:
    """The (status, message) this run writes to sync_log.

    `degraded` on the SILENT path too, not only when there was news: the alarm
    is just as dead on a quiet day.
    """
    if unreachable:
        return "degraded", f"{note}; NOT DELIVERED - {unreachable}"
    if push_error:
        return "degraded", f"{note}; push failed - {push_error}"
    return "ok", note


class RunResult(NamedTuple):
    message: str | None   # sent (or, with dry_run, would be); None = nothing new
    status: str           # sync_log status for this run
    note: str             # sync_log message for this run


def run(issues: Sequence[wh.Issue], conn: sqlite3.Connection, today: date,
        dest: str = DEFAULT_DEST, dry_run: bool = False, force: bool = False,
        digest_weekday: int = DIGEST_WEEKDAY,
        error_repeat_days: int = ERROR_REPEAT_DAYS) -> RunResult:
    """Diff `issues` against the stored state, record, and push if changed."""
    conn.executescript(DDL)
    previous = load_state(conn)
    buckets = classify(issues, previous)
    counts = {key: len(value) for key, value in buckets.items()}
    print(f"health: {counts['new']} new, {counts['escalated']} escalated, "
          f"{counts['resolved']} recovered, {counts['standing']} standing")
    unreachable = undeliverable(dest)
    if unreachable:
        print(f"WARNING: {unreachable} - nothing here can reach a person")

    digest = today.weekday() == digest_weekday
    if force:
        buckets["new"] = [i for i in issues if i.severity != wh.WARN]
        digest = True
    message = build_message(buckets, today, digest, previous, error_repeat_days)

    if message is None:
        print("Nothing new - staying silent (the normal outcome).")
        if not dry_run:
            save_state(conn, issues, previous, today, notified=False)
        return RunResult(None, *run_outcome("no change", unreachable))

    print()
    print(message)
    if dry_run:
        print("\n[dry-run] nothing recorded, nothing sent")
        return RunResult(message, *run_outcome("dry run", unreachable))

    # RECORD FIRST: the record is what suppresses a duplicate tomorrow, so it
    # must survive a failed push. notified= only when something can actually
    # be delivered, so the record stays honest about what reached a person.
    save_state(conn, issues, previous, today, notified=not unreachable)
    push_error = None
    if unreachable:
        print(f"\nNot pushed: {unreachable}")
    else:
        # notify.send is best-effort and never raises; it returns what failed.
        failures = notify.send(message, dest=dest)
        push_error = "; ".join(failures) if failures else None
    return RunResult(message, *run_outcome("change announced", unreachable,
                                           push_error))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Notify only when warehouse health changes.")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the decision; record nothing, send nothing")
    parser.add_argument("--force", action="store_true",
                        help="send the full current state (e.g. after "
                             "configuring a webhook) and record it")
    parser.add_argument("--dest", default=DEFAULT_DEST,
                        help="notify.py destination name (default "
                             f"{DEFAULT_DEST!r} -> WAREHOUSE_HEALTH_* env vars)")
    parser.add_argument("--config", type=Path,
                        help="health config JSON (same as warehouse_health.py)")
    parser.add_argument("--digest-weekday", type=int, default=DIGEST_WEEKDAY,
                        help="weekday for the digest of standing ERROR and "
                             "DEGRADED checks, 0=Monday; -1 disables "
                             "(default 0)")
    parser.add_argument("--error-repeat-days", type=int, default=ERROR_REPEAT_DAYS,
                        help="repeat an unfixed ERROR every N days until it "
                             "clears; 0 = only in the weekly digest (default 1)")
    args = parser.parse_args(argv)

    started = db.now()
    try:
        config = wh.load_config(args.config)
    except wh.ConfigError as exc:
        print(f"health config error: {exc}", file=sys.stderr)
        return 2
    try:
        ro = wh.open_readonly()
    except (FileNotFoundError, sqlite3.Error) as exc:
        print(f"[ERROR] warehouse: {exc}", file=sys.stderr)
        return 1
    try:
        issues = wh.collect_issues(ro, config=config)
    finally:
        ro.close()

    today = wh.today_local()
    conn = db.connect()
    try:
        result = run(issues, conn, today, dest=args.dest,
                     dry_run=args.dry_run, force=args.force,
                     digest_weekday=args.digest_weekday,
                     error_repeat_days=args.error_repeat_days)
    finally:
        conn.close()
    if not args.dry_run:
        db.log_sync(SYNC_PLATFORM, started, len(issues), result.status,
                    result.note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
