"""warehouse_health: three severities, an escalation clock, configurable lists.

Each escalation test pins one half of the design, and the halves pull in
opposite directions on purpose:
  * an expected pause must NOT go red     (or the signal is noise)
  * a pause that ages out MUST go red     (or the fix is just suppression)

Hermetic: in-memory or temp-file SQLite only.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import warehouse_health as wh
from warehouse import db

SYNC_LOG_DDL = (
    "CREATE TABLE sync_log "
    "(id INTEGER PRIMARY KEY, platform TEXT, started_at TEXT, "
    " finished_at TEXT, rows_written INTEGER, status TEXT, message TEXT)"
)


def _log(conn, rows):
    conn.executemany(
        "INSERT INTO sync_log "
        "(platform, started_at, finished_at, rows_written, status, message) "
        "VALUES (?,?,?,?,?,?)",
        rows,
    )


def _run(platform, day, status="ok", rows=100, message=""):
    return (platform, f"{day}T04:00:00Z", f"{day}T05:00:00Z", rows, status,
            message)


class _Conn(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(SYNC_LOG_DDL)

    def tearDown(self) -> None:
        self.conn.close()


class FreshnessTests(_Conn):
    def setUp(self) -> None:
        super().setUp()
        self.conn.execute("CREATE TABLE feed (day TEXT)")
        self.spec = (wh.FreshnessSpec("test", "SELECT MAX(day) FROM feed", 2),)

    def test_fresh_feed_has_no_issue(self) -> None:
        self.conn.execute("INSERT INTO feed VALUES ('2026-07-27')")
        self.assertEqual(
            wh.check_freshness(self.conn, date(2026, 7, 28), self.spec), [])

    def test_stale_feed_is_error(self) -> None:
        self.conn.execute("INSERT INTO feed VALUES ('2026-07-20')")
        issues = wh.check_freshness(self.conn, date(2026, 7, 28), self.spec)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].severity, wh.ERROR)
        self.assertIn("8 days old", issues[0].message)

    def test_a_feed_that_never_produced_anything_says_so(self) -> None:
        issues = wh.check_freshness(self.conn, date(2026, 7, 28), self.spec)
        self.assertIn("never recorded", issues[0].message)

    def test_a_broken_query_is_an_error_not_a_crash(self) -> None:
        spec = (wh.FreshnessSpec("bad", "SELECT MAX(x) FROM no_such_table", 2),)
        issues = wh.check_freshness(self.conn, date(2026, 7, 28), spec)
        self.assertIn("query failed", issues[0].message)

    def test_out_of_season_spec_is_skipped_in_season_is_checked(self) -> None:
        self.conn.execute("INSERT INTO feed VALUES ('2026-01-01')")
        spec = (wh.FreshnessSpec(
            "seasonal", "SELECT MAX(day) FROM feed", 2,
            expected_on=lambda d: d.month in (9, 10)),)
        self.assertEqual(
            wh.check_freshness(self.conn, date(2026, 12, 1), spec), [])
        self.assertEqual(len(wh.check_freshness(
            self.conn, date(2026, 10, 1), spec)), 1)

    def test_unseen_platform_spec_is_skipped_only_when_asked(self) -> None:
        spec = (wh.FreshnessSpec("t", "SELECT MAX(day) FROM feed", 2,
                                 platform="google"),)
        self.assertEqual(wh.check_freshness(
            self.conn, date(2026, 7, 28), spec, seen=set()), [])
        self.assertEqual(len(wh.check_freshness(
            self.conn, date(2026, 7, 28), spec, seen=None)), 1)


class HourlyFreshnessTests(_Conn):
    """A writer that runs more often than daily needs a limit in hours: at
    day grain one that dies just after midnight still reads "today"."""

    SPEC = wh.FreshnessSpec(
        "heartbeat",
        "SELECT MAX(started_at) FROM sync_log WHERE platform='heartbeat'",
        max_age_hours=3)

    def check(self, started, now, spec=None, **kw):
        self.conn.execute("DELETE FROM sync_log WHERE platform='heartbeat'")
        _log(self.conn, [("heartbeat", started, None, 1, "ok", "")])
        return wh.check_freshness(self.conn, now.date(), (spec or self.SPEC,),
                                  now=now, **kw)

    def test_silent_for_five_hours_is_an_error_the_same_day(self) -> None:
        # Same calendar date: a day-grain limit reads this as age 0, fresh.
        issues = self.check("2026-07-28T09:00:00+00:00",
                            datetime(2026, 7, 28, 14, 0, tzinfo=timezone.utc))
        self.assertEqual([i.severity for i in issues], [wh.ERROR])
        self.assertIn("5.0 hours old (limit 3h)", issues[0].message)

    def test_a_recent_heartbeat_is_fresh_across_midnight(self) -> None:
        self.assertEqual(
            self.check("2026-07-28T23:30:00+00:00",
                       datetime(2026, 7, 29, 0, 45, tzinfo=timezone.utc)), [])

    def test_now_in_another_zone_is_compared_as_an_instant(self) -> None:
        behind = timezone(timedelta(hours=-7))
        now = datetime(2026, 7, 28, 14, 0, tzinfo=behind)      # 21:00 UTC
        self.assertEqual(self.check("2026-07-28T20:30:00+00:00", now), [])
        self.assertTrue(self.check("2026-07-28T15:00:00+00:00", now))

    def test_a_timestamp_without_an_offset_is_read_as_utc(self) -> None:
        now = datetime(2026, 7, 28, 14, 0, tzinfo=timezone.utc)
        self.assertEqual(self.check("2026-07-28 12:30:00", now), [])
        self.assertEqual(self.check("2026-07-28T12:30:00Z", now), [])

    def test_a_bare_date_cannot_be_aged_in_hours(self) -> None:
        self.conn.execute("CREATE TABLE feed (day TEXT)")
        self.conn.execute("INSERT INTO feed (day) VALUES ('2026-07-28')")
        spec = wh.FreshnessSpec("feed", "SELECT MAX(day) FROM feed",
                                max_age_hours=3)
        issues = wh.check_freshness(
            self.conn, date(2026, 7, 28), (spec,),
            now=datetime(2026, 7, 28, 1, 0, tzinfo=timezone.utc))
        self.assertEqual([i.severity for i in issues], [wh.ERROR])
        self.assertIn("no time of day", issues[0].message)

    def test_never_recorded_is_still_its_own_finding(self) -> None:
        issues = wh.check_freshness(
            self.conn, date(2026, 7, 28), (self.SPEC,),
            now=datetime(2026, 7, 28, 1, 0, tzinfo=timezone.utc))
        self.assertIn("never recorded", issues[0].message)

    def test_a_paused_owner_softens_an_hourly_spec_too(self) -> None:
        owned = wh.FreshnessSpec(
            "heartbeat",
            "SELECT MAX(started_at) FROM sync_log WHERE platform='heartbeat'",
            owner_platform="poller", max_age_hours=3)
        _log(self.conn, [_run("poller", "2026-07-27"),
                         _run("poller", "2026-07-28", "degraded")])
        issues = self.check("2026-07-28T02:00:00+00:00",
                            datetime(2026, 7, 28, 14, 0, tzinfo=timezone.utc),
                            spec=owned)
        self.assertEqual([i.severity for i in issues], [wh.DEGRADED])

    def test_exactly_one_limit_is_required(self) -> None:
        for kwargs in ({}, {"max_age_days": 1, "max_age_hours": 3},
                       {"max_age_hours": 0}, {"max_age_hours": True},
                       {"max_age_hours": "3"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(TypeError):
                wh.FreshnessSpec("x", "SELECT 1", **kwargs)

    def test_config_accepts_hours_and_rejects_both_or_neither(self) -> None:
        base = {"name": "heartbeat", "sql": "SELECT 1"}
        cfg = wh.parse_config({"freshness": [{**base, "max_age_hours": 1.5}]})
        self.assertEqual(cfg.freshness[0].max_age_hours, 1.5)
        self.assertIsNone(cfg.freshness[0].max_age_days)
        for bad in ({**base}, {**base, "max_age_days": 1, "max_age_hours": 2},
                    {**base, "max_age_hours": -1}):
            with self.subTest(bad=bad), self.assertRaises(wh.ConfigError):
                wh.parse_config({"freshness": [bad]})

    def test_collect_issues_passes_its_clock_through(self) -> None:
        _log(self.conn, [("heartbeat", "2026-07-28T09:00:00+00:00", None, 1,
                          "ok", "")])
        cfg = wh.parse_config({
            "status_platforms": {}, "volume": [], "snapshot_tables": [],
            "date_series": [],
            "freshness": [{"name": "heartbeat", "max_age_hours": 3,
                           "sql": self.SPEC.sql}]})
        now = datetime(2026, 7, 28, 14, 0, tzinfo=timezone.utc)
        self.assertEqual([i.check for i in wh.collect_issues(self.conn, now, cfg)],
                         ["freshness:heartbeat"])
        early = datetime(2026, 7, 28, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(wh.collect_issues(self.conn, early, cfg), [])


class FlexportReturnsFreshnessTests(unittest.TestCase):
    """The returns spec must read return ACTIVITY, never synced_at: a walk
    that keeps re-reading one old page refreshes synced_at every day while no
    new return ever lands."""

    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            "CREATE TABLE flexport_returns (id INTEGER PRIMARY KEY, status TEXT, "
            "shipped_at TEXT, received_at TEXT, inspected_at TEXT, synced_at TEXT)")
        self.spec = tuple(s for s in wh.parse_config().freshness
                          if s.name == "flexport_returns")
        self.assertEqual(len(self.spec), 1)

    def tearDown(self) -> None:
        self.conn.close()

    def test_freshly_synced_but_stale_activity_is_flagged(self) -> None:
        self.conn.execute(
            "INSERT INTO flexport_returns VALUES (1, 'PROCESSED', NULL, "
            "'2026-07-23T14:56:12.000Z', '2026-07-23T18:54:04.000Z', "
            "'2026-10-14T12:01:16+00:00')")
        issues = wh.check_freshness(self.conn, date(2026, 10, 14), self.spec)
        self.assertEqual(issues[0].severity, wh.ERROR)
        self.assertIn("2026-07-23", issues[0].message)

    def test_placeholder_dates_never_count_as_activity(self) -> None:
        self.conn.execute(
            "INSERT INTO flexport_returns VALUES (1, 'CREATED', "
            "'0000-00-00 00:00:00', NULL, NULL, '2026-10-14T12:00:00+00:00')")
        issues = wh.check_freshness(self.conn, date(2026, 10, 14), self.spec)
        self.assertIn("never recorded", issues[0].message)


class StatusEscalationTests(_Conn):
    def test_latest_status_uses_start_time_for_overlapping_runs(self) -> None:
        _log(self.conn, [
            ("flexport", "2026-07-28T16:30:00-07:00", "2026-07-28T17:05:00-07:00",
             0, "error", "older run failed late"),
            ("flexport", "2026-07-28T16:41:00-07:00", "2026-07-28T16:48:00-07:00",
             10, "ok", ""),
        ])
        self.assertEqual(wh.check_recent_statuses(
            self.conn, date(2026, 7, 28), platforms=("flexport",)), [])

    def test_recent_pause_is_degraded_not_error(self) -> None:
        _log(self.conn, [_run("flexport_orders", "2026-09-08"),
                         _run("flexport_orders", "2026-09-10", "degraded", 0,
                              "upstream 500")])
        issues = wh.check_recent_statuses(
            self.conn, date(2026, 9, 10), platforms=("flexport_orders",))
        self.assertEqual(issues[0].severity, wh.DEGRADED)

    def test_pause_past_the_clock_escalates_to_error(self) -> None:
        """The half that stops this being mere suppression."""
        _log(self.conn, [_run("flexport_inbounds", "2026-08-25"),
                         _run("flexport_inbounds", "2026-09-10", "degraded", 0,
                              "upstream 504")])
        issues = wh.check_recent_statuses(
            self.conn, date(2026, 9, 10), platforms=("flexport_inbounds",))
        self.assertEqual(issues[0].severity, wh.ERROR)
        self.assertIn("16 days", issues[0].message)

    def test_escalation_clock_is_configurable(self) -> None:
        _log(self.conn, [_run("x", "2026-09-07"),
                         _run("x", "2026-09-10", "degraded", 0)])
        issues = wh.check_recent_statuses(
            self.conn, date(2026, 9, 10), platforms=("x",),
            escalate_after_days=2)
        self.assertEqual(issues[0].severity, wh.ERROR)

    def test_never_successful_feed_escalates_from_its_first_run(self) -> None:
        _log(self.conn, [_run("new", "2026-09-01", "degraded", 0),
                         _run("new", "2026-09-10", "degraded", 0)])
        issues = wh.check_recent_statuses(
            self.conn, date(2026, 9, 10), platforms=("new",))
        self.assertEqual(issues[0].severity, wh.ERROR)

    def test_error_status_is_never_tolerated(self) -> None:
        _log(self.conn, [_run("tiktok", "2026-09-10", "error", 0, "boom")])
        issues = wh.check_recent_statuses(
            self.conn, date(2026, 9, 10), platforms=("tiktok",))
        self.assertEqual(issues[0].severity, wh.ERROR)

    def test_a_feed_that_stopped_running_is_reported(self) -> None:
        """A check that skips old platforms goes silent exactly when a feed
        dies."""
        _log(self.conn, [_run("gmc_pricing", "2026-09-01")])
        issues = wh.check_recent_statuses(
            self.conn, date(2026, 9, 10), platforms=("gmc_pricing",))
        self.assertEqual(issues[0].severity, wh.ERROR)
        self.assertIn("no run in 9 days", issues[0].message)

    def test_staleness_limit_is_per_platform(self) -> None:
        """A monthly feed nine days after its run is fine; a daily one is not."""
        _log(self.conn, [_run("monthly_feed", "2026-09-01"),
                         _run("daily_feed", "2026-09-01")])
        issues = wh.check_recent_statuses(
            self.conn, date(2026, 9, 10),
            platforms={"monthly_feed": 40, "daily_feed": 3})
        self.assertEqual([i.check for i in issues], ["sync_status:daily_feed"])

    def test_a_platform_that_vanished_entirely_is_reported(self) -> None:
        """Iterates the DECLARED list, so absence is a finding (strict)."""
        issues = wh.check_recent_statuses(
            self.conn, date(2026, 9, 10), platforms=("ghost_feed",))
        self.assertEqual(issues[0].severity, wh.ERROR)
        self.assertIn("no sync_log row has ever been written",
                      issues[0].message)

    def test_unconfigured_platform_is_quiet_in_only_seen_mode(self) -> None:
        issues = wh.check_recent_statuses(
            self.conn, date(2026, 9, 10), platforms=("ghost_feed",),
            seen=set())
        self.assertEqual(issues, [])


class AutoVolumeTests(_Conn):
    """A platform that normally writes rows and has stopped, whatever it logged."""

    TODAY = date(2026, 9, 20)

    def _days(self, platform, pattern, status="ok"):
        """pattern[0] is the newest run; one run per day back from TODAY."""
        from datetime import timedelta
        return [_run(platform, (self.TODAY - timedelta(days=i)).isoformat(),
                     status=status, rows=rows) for i, rows in enumerate(pattern)]

    def test_a_tolerated_degraded_no_op_streak_is_caught(self) -> None:
        """A scheduled job skipping itself: `degraded`, 0 rows, every night."""
        _log(self.conn, self._days("nightly_copy", [0, 0, 0], "degraded")[:3]
             + self._days("nightly_copy", [0, 0, 0] + [500] * 10)[3:])
        issues = wh.check_auto_volume(self.conn, self.TODAY)
        self.assertEqual([i.check for i in issues], ["auto_volume:nightly_copy"])
        self.assertEqual(issues[0].severity, wh.DEGRADED)

    def test_it_escalates_once_the_streak_has_stood_the_clock(self) -> None:
        _log(self.conn, self._days("feed", [0] * 9 + [40] * 10))
        self.assertEqual(
            wh.check_auto_volume(self.conn, self.TODAY)[0].severity, wh.ERROR)

    def test_a_platform_that_never_writes_rows_has_no_baseline(self) -> None:
        _log(self.conn, self._days("probe", [0] * 20))
        self.assertEqual(wh.check_auto_volume(self.conn, self.TODAY), [])

    def test_an_occasional_empty_day_is_not_a_streak(self) -> None:
        _log(self.conn, self._days("feed", [0, 0, 12, 0, 9, 14, 11, 8, 10, 13]))
        self.assertEqual(wh.check_auto_volume(self.conn, self.TODAY), [])

    def test_too_little_history_is_no_opinion_and_skip_is_honoured(self) -> None:
        _log(self.conn, self._days("new_feed", [0, 0, 0, 5, 5]))
        _log(self.conn, self._days("listed", [0] * 4 + [3] * 10))
        self.assertEqual(
            wh.check_auto_volume(self.conn, self.TODAY, skip=["listed"]), [])


class VolumeTests(_Conn):
    """rows_written is recorded on every run; reading it is what catches a
    sync that logs `ok` on an empty pull forever."""

    spec = (wh.VolumeSpec("gmc_visibility", max_zero_streak=2),)

    def test_successful_but_empty_runs_are_an_error(self) -> None:
        _log(self.conn, [_run("gmc_visibility", f"2026-09-0{d}", rows=0)
                         for d in (6, 7, 8)])
        issues = wh.check_volume(self.conn, date(2026, 9, 8), self.spec)
        self.assertEqual(issues[0].severity, wh.ERROR)
        self.assertIn("0 rows", issues[0].message)

    def test_one_non_empty_run_in_the_streak_clears_it(self) -> None:
        """A STREAK, not a floor."""
        _log(self.conn, [_run("gmc_visibility", "2026-09-06", rows=0),
                         _run("gmc_visibility", "2026-09-07", rows=186),
                         _run("gmc_visibility", "2026-09-08", rows=0)])
        self.assertEqual(wh.check_volume(self.conn, date(2026, 9, 8),
                                         self.spec), [])

    def test_too_few_recent_runs_to_judge_stays_silent(self) -> None:
        _log(self.conn, [_run("gmc_visibility", "2026-09-08", rows=0)])
        self.assertEqual(wh.check_volume(self.conn, date(2026, 9, 8),
                                         self.spec), [])

    def test_pipeline_platforms_carry_no_volume_spec(self) -> None:
        """Pipelines log 0 rows by construction."""
        for spec in wh.parse_config().volume:
            with self.subTest(platform=spec.platform):
                self.assertNotIn("pipeline", spec.platform)


class FreshnessOwnershipTests(_Conn):
    """A table cannot be fresh while its own writer is paused."""

    def setUp(self) -> None:
        super().setUp()
        self.conn.execute("CREATE TABLE feed (day TEXT)")
        self.conn.execute("INSERT INTO feed VALUES ('2026-09-01')")
        self.spec = (wh.FreshnessSpec("owned", "SELECT MAX(day) FROM feed", 4,
                                      owner_platform="flexport_orders"),)

    def test_staleness_under_a_paused_owner_is_degraded(self) -> None:
        _log(self.conn, [_run("flexport_orders", "2026-09-07"),
                         _run("flexport_orders", "2026-09-10", "degraded", 0)])
        issues = wh.check_freshness(self.conn, date(2026, 9, 10), self.spec)
        self.assertEqual(issues[0].severity, wh.DEGRADED)
        self.assertIn("consequence of flexport_orders", issues[0].message)

    def test_a_paused_owner_cannot_soften_staleness_forever(self) -> None:
        """An owner that logs `ok` every few days never passes its own clock
        while the table falls further behind; the table's lag caps it."""
        _log(self.conn, [_run("flexport_orders", "2026-09-11"),
                         _run("flexport_orders", "2026-09-12", "degraded")])
        issues = wh.check_freshness(self.conn, date(2026, 9, 12), self.spec)
        self.assertEqual(issues[0].severity, wh.DEGRADED)  # 11d = 4 + 7

        _log(self.conn, [_run("flexport_orders", "2026-09-19"),
                         _run("flexport_orders", "2026-09-20", "degraded")])
        issues = wh.check_freshness(self.conn, date(2026, 9, 20), self.spec)
        self.assertEqual(issues[0].severity, wh.ERROR)

    def test_staleness_under_a_healthy_owner_stays_an_error(self) -> None:
        """A sync that says `ok` while its table goes stale must NOT be
        softened."""
        _log(self.conn, [_run("flexport_orders", "2026-09-10")])
        issues = wh.check_freshness(self.conn, date(2026, 9, 10), self.spec)
        self.assertEqual(issues[0].severity, wh.ERROR)

    def test_gmc_visibility_is_not_owned_by_its_own_sync(self) -> None:
        """It can log `ok` while writing nothing, so ownership would re-hide
        the outage this check exists for."""
        spec = next(s for s in wh.parse_config().freshness
                    if s.name == "gmc_visibility")
        self.assertIsNone(spec.owner_platform)


class GapTests(_Conn):
    def test_snapshot_gaps_ignore_days_before_the_first_snapshot(self) -> None:
        self.conn.execute("CREATE TABLE snap (snapshot_date TEXT)")
        self.conn.executemany("INSERT INTO snap VALUES (?)", [
            ("2026-09-05",), ("2026-09-06",), ("2026-09-08",), ("2026-09-09",)])
        issues = wh.check_snapshot_gaps(
            self.conn, date(2026, 9, 10),
            (wh.SnapshotSpec("snap", "snap"),), lookback_days=21)
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0].severity, wh.WARN)
        self.assertIn("1 missing day(s): 2026-09-07", issues[0].message)

    def test_missing_snapshot_table_is_a_warning(self) -> None:
        issues = wh.check_snapshot_gaps(
            self.conn, date(2026, 9, 10), (wh.SnapshotSpec("x", "nope"),))
        self.assertEqual(issues[0].severity, wh.WARN)

    def test_historical_gaps_respect_verified_empty_dates(self) -> None:
        self.conn.execute("CREATE TABLE s (d TEXT)")
        self.conn.executemany("INSERT INTO s VALUES (?)", [
            ("2026-01-01",), ("2026-01-03",), ("2026-01-06",)])
        spec = (wh.SeriesSpec("s", "SELECT d FROM s"),)
        issues = wh.check_historical_date_gaps(
            self.conn, spec, {"s": [date(2026, 1, 2)]})
        self.assertIn("2026-01-04..2026-01-05", issues[0].message)
        self.assertNotIn("2026-01-02", issues[0].message)

    def test_date_ranges_are_compacted(self) -> None:
        self.assertEqual(
            wh._compress_dates([date(2026, 7, 1), date(2026, 7, 2),
                                date(2026, 7, 4)]),
            "2026-07-01..2026-07-02, 2026-07-04")


class ConfigTests(unittest.TestCase):
    def test_defaults_parse(self) -> None:
        config = wh.parse_config()
        self.assertTrue(config.only_seen_platforms)
        self.assertIn("shopify", config.status_platforms)
        self.assertTrue(config.freshness)

    def test_print_config_output_round_trips(self) -> None:
        """--print-config is the documented starting point for health.json,
        so its output must be a valid config as-is."""
        dumped = json.loads(json.dumps(wh.DEFAULT_CONFIG))
        self.assertEqual(wh.parse_config(dumped), wh.parse_config())

    def test_example_config_loads(self) -> None:
        config = wh.load_config(wh.HERE / "health.example.json")
        self.assertFalse(config.only_seen_platforms)
        self.assertIn("historical_gaps:ga4", config.disable)

    def test_a_key_replaces_its_default_wholesale(self) -> None:
        config = wh.parse_config({"status_platforms": {"only_me": 5}})
        self.assertEqual(dict(config.status_platforms), {"only_me": 5})

    def test_status_platforms_may_be_a_plain_list(self) -> None:
        config = wh.parse_config({"status_platforms": ["a", "b"]})
        self.assertEqual(dict(config.status_platforms),
                         {"a": wh.STALE_RUN_DAYS, "b": wh.STALE_RUN_DAYS})

    def test_bad_configs_are_rejected(self) -> None:
        for raw in ({"escalate_afterdays": 7},
                    {"escalate_after_days": "7"},
                    {"freshness": [{"name": "x", "sql": "SELECT 1",
                                    "max_age_days": 2, "typo": 1}]},
                    {"freshness": [{"name": "x"}]},
                    {"verified_empty_dates": {"x": ["not-a-date"]}},
                    {"only_seen_platforms": "yes"}):
            with self.subTest(raw=raw), self.assertRaises(wh.ConfigError):
                wh.parse_config(raw)

    def test_missing_config_file_means_defaults(self) -> None:
        self.assertEqual(wh.load_config(Path("no/such/health.json")),
                         wh.parse_config())

    def test_default_freshness_tables_belong_to_the_public_schema(self) -> None:
        """Every default spec queries a table some script in this repo creates
        -- no leftovers from a private schema."""
        sources = "\n".join(p.read_text(encoding="utf-8", errors="ignore")
                            for p in list(wh.HERE.glob("*.py"))
                            + list((wh.HERE / "warehouse").glob("*.sql")))
        import re
        for spec in wh.parse_config().freshness:
            for table in re.findall(r"FROM\s+([a-z_]+)", spec.sql):
                with self.subTest(spec=spec.name, table=table):
                    self.assertRegex(
                        sources,
                        rf"CREATE TABLE IF NOT EXISTS {table}\b")


class CollectIssuesTests(_Conn):
    NOW = datetime(2026, 9, 10, 9, 0)

    def test_empty_sync_log_is_an_error_not_all_clear(self) -> None:
        issues = wh.collect_issues(self.conn, self.NOW)
        self.assertEqual([(i.severity, i.check) for i in issues],
                         [(wh.ERROR, "sync_log")])

    def test_unconfigured_connectors_stay_quiet_by_default(self) -> None:
        """Someone running one platform must not see errors for the rest."""
        self.conn.execute("CREATE TABLE ad_metrics (platform TEXT, date TEXT)")
        self.conn.execute("INSERT INTO ad_metrics VALUES ('meta','2026-09-09')")
        _log(self.conn, [_run("meta", "2026-09-10")])
        config = wh.parse_config({"date_series": [], "volume": []})
        self.assertEqual(wh.collect_issues(self.conn, self.NOW, config), [])

    def test_strict_mode_reports_every_declared_platform(self) -> None:
        _log(self.conn, [_run("meta", "2026-09-10")])
        config = wh.parse_config({
            "only_seen_platforms": False, "status_platforms": ["meta", "google"],
            "freshness": [], "volume": [], "snapshot_tables": [],
            "date_series": []})
        issues = wh.collect_issues(self.conn, self.NOW, config)
        self.assertEqual([i.check for i in issues], ["sync_status:google"])

    def test_disable_drops_matching_checks(self) -> None:
        _log(self.conn, [_run("a", "2026-09-10", "error"),
                         _run("b", "2026-09-10", "error")])
        config = wh.parse_config({
            "status_platforms": ["a", "b"], "freshness": [], "volume": [],
            "snapshot_tables": [], "date_series": [],
            "disable": ["sync_status:a*"]})
        issues = wh.collect_issues(self.conn, self.NOW, config)
        self.assertEqual([i.check for i in issues], ["sync_status:b"])

    def test_issues_are_sorted_most_serious_first(self) -> None:
        _log(self.conn, [_run("a", "2026-09-09"),
                         _run("a", "2026-09-10", "degraded"),
                         _run("b", "2026-09-10", "error")])
        config = wh.parse_config({
            "status_platforms": ["a", "b"], "freshness": [], "volume": [],
            "snapshot_tables": [], "date_series": []})
        issues = wh.collect_issues(self.conn, self.NOW, config)
        self.assertEqual([i.severity for i in issues], [wh.ERROR, wh.DEGRADED])


class ScheduledJobTests(_Conn):
    TODAY = date(2026, 7, 30)  # a Thursday
    WEEKLY = wh.ScheduledJobSpec("weekly_job", 8)
    DESIGNED_DEGRADED = wh.ScheduledJobSpec(
        "review_job", 4, frozenset({"ok", "degraded"}))

    def check(self, *specs):
        return wh.check_scheduled_jobs(self.conn, self.TODAY, specs)

    def test_never_ran_is_error(self) -> None:
        issues = self.check(self.WEEKLY)
        self.assertEqual([i.severity for i in issues], [wh.ERROR])
        self.assertIn("ever been written", issues[0].message)

    def test_recent_ok_is_silent_even_days_after_the_run(self) -> None:
        # Six days without a run would be a daily feed's outage, not a weekly one.
        _log(self.conn, [_run("weekly_job", "2026-07-24")])
        self.assertEqual(self.check(self.WEEKLY), [])

    def test_too_old_is_error(self) -> None:
        _log(self.conn, [_run("weekly_job", "2026-07-20")])
        issues = self.check(self.WEEKLY)
        self.assertEqual([i.severity for i in issues], [wh.ERROR])
        self.assertIn("no run in 10 days", issues[0].message)

    def test_unexpected_status_is_error(self) -> None:
        _log(self.conn, [_run("weekly_job", "2026-07-24", "error",
                              message="boom")])
        issues = self.check(self.WEEKLY)
        self.assertEqual([i.severity for i in issues], [wh.ERROR])
        self.assertIn("boom", issues[0].message)

    def test_degraded_is_error_unless_it_is_the_designed_output(self) -> None:
        _log(self.conn, [_run("weekly_job", "2026-07-28", "degraded"),
                         _run("review_job", "2026-07-28", "degraded")])
        issues = self.check(self.WEEKLY, self.DESIGNED_DEGRADED)
        self.assertEqual([i.check for i in issues], ["sync_status:weekly_job"])

    def test_designed_degraded_never_escalates_with_age(self) -> None:
        # Weeks of degraded-only history: the escalation clock would go red
        # waiting for an `ok` this job never writes.
        _log(self.conn, [_run("review_job", d, "degraded")
                         for d in ("2026-07-02", "2026-07-16", "2026-07-29")])
        self.assertEqual(self.check(self.DESIGNED_DEGRADED), [])

    # A job whose BLOCKED result shares `degraded` with its routine one.
    GUARDED = wh.ScheduledJobSpec(
        "review_job", 4, frozenset({"ok", "degraded"}),
        blocked_prefix="[BLOCKED] ", blocked_escalate_days=2)

    def test_a_routine_designed_degraded_stays_silent_with_a_block_tag_set(self) -> None:
        _log(self.conn, [_run("review_job", "2026-07-29", "degraded",
                              message="proposal waiting for review")])
        self.assertEqual(self.check(self.GUARDED), [])

    def test_a_blocked_run_is_visible_from_the_first_day(self) -> None:
        _log(self.conn, [_run("review_job", "2026-07-29", "degraded",
                              message="[BLOCKED] input file is stale")])
        issues = self.check(self.GUARDED)
        self.assertEqual([i.severity for i in issues], [wh.DEGRADED])
        self.assertIn("blocked for 1 day(s) since 2026-07-29", issues[0].message)
        self.assertIn("input file is stale", issues[0].message)

    def test_a_block_that_stands_past_its_clock_is_an_error(self) -> None:
        _log(self.conn, [_run("review_job", d, "degraded",
                              message="[BLOCKED] input file is stale")
                         for d in ("2026-07-27", "2026-07-28", "2026-07-29")])
        issues = self.check(self.GUARDED)
        self.assertEqual([i.severity for i in issues], [wh.ERROR])
        self.assertIn("blocked for 3 day(s) since 2026-07-27", issues[0].message)

    def test_the_block_clock_is_days_not_runs(self) -> None:
        # Four runs in one day must not age the block four times as fast.
        _log(self.conn, [("review_job", f"2026-07-29T0{h}:00:00Z", None, 0,
                          "degraded", "[BLOCKED] input file is stale")
                         for h in range(4)])
        self.assertEqual([i.severity for i in self.check(self.GUARDED)],
                         [wh.DEGRADED])

    def test_an_unblocked_run_restarts_the_block_clock(self) -> None:
        _log(self.conn, [
            _run("review_job", "2026-07-20", "degraded", message="[BLOCKED] a"),
            _run("review_job", "2026-07-28", "degraded", message="waiting"),
            _run("review_job", "2026-07-29", "degraded", message="[BLOCKED] b")])
        issues = self.check(self.GUARDED)
        self.assertEqual([i.severity for i in issues], [wh.DEGRADED])
        self.assertIn("since 2026-07-29", issues[0].message)

    def test_a_cleared_block_is_silent(self) -> None:
        _log(self.conn, [
            _run("review_job", "2026-07-20", "degraded", message="[BLOCKED] a"),
            _run("review_job", "2026-07-29", "degraded", message="waiting")])
        self.assertEqual(self.check(self.GUARDED), [])

    def test_block_settings_come_as_a_pair(self) -> None:
        for kwargs in ({"blocked_prefix": "[BLOCKED] "},
                       {"blocked_escalate_days": 2},
                       {"blocked_prefix": "", "blocked_escalate_days": 2}):
            with self.subTest(kwargs=kwargs), self.assertRaises(TypeError):
                wh.ScheduledJobSpec("review_job", 4, **kwargs)
        cfg = wh.parse_config({"scheduled_jobs": [
            {"platform": "review_job", "max_age_days": 4,
             "expected_statuses": ["ok", "degraded"],
             "blocked_prefix": "[BLOCKED] ", "blocked_escalate_days": 2}]})
        self.assertEqual(cfg.scheduled_jobs, (self.GUARDED,))
        with self.assertRaises(wh.ConfigError):
            wh.parse_config({"scheduled_jobs": [
                {"platform": "review_job", "max_age_days": 4,
                 "blocked_prefix": "[BLOCKED] "}]})

    def test_judged_on_started_at_for_a_run_that_never_finished(self) -> None:
        _log(self.conn, [("weekly_job", "2026-07-27T04:00:00Z", None, 0,
                          "running", "")])
        issues = self.check(wh.ScheduledJobSpec(
            "weekly_job", 8, frozenset({"ok", "running"})))
        self.assertEqual(issues, [])

    def test_config_parses_scheduled_jobs(self) -> None:
        cfg = wh.parse_config({"scheduled_jobs": [
            {"platform": "weekly_job", "max_age_days": 8,
             "expected_statuses": ["OK", "degraded"]}]})
        self.assertEqual(cfg.scheduled_jobs, (wh.ScheduledJobSpec(
            "weekly_job", 8, frozenset({"ok", "degraded"})),))
        self.assertEqual(wh.parse_config().scheduled_jobs, ())

    def test_config_rejects_a_bare_string_of_statuses(self) -> None:
        with self.assertRaises(wh.ConfigError):
            wh.parse_config({"scheduled_jobs": [
                {"platform": "weekly_job", "max_age_days": 8,
                 "expected_statuses": "ok"}]})

    def test_collect_issues_runs_the_scheduled_tier(self) -> None:
        _log(self.conn, [_run("google", "2026-07-30")])
        cfg = wh.parse_config({
            "status_platforms": {}, "freshness": [], "volume": [],
            "snapshot_tables": [], "date_series": [],
            "scheduled_jobs": [{"platform": "weekly_job", "max_age_days": 8}]})
        issues = wh.collect_issues(self.conn, datetime(2026, 7, 30, 9), cfg)
        self.assertEqual([i.check for i in issues], ["sync_status:weekly_job"])

    def test_health_alerts_is_watched_by_default(self) -> None:
        self.assertIn("health_alerts", wh.DEFAULT_STATUS_PLATFORMS)

    def test_pipeline_row_is_freshness_only(self) -> None:
        """The docs/health.md and health.example.json recipe: a failed step is
        already reported under its own platform, so the run row is judged on
        age alone. A runner that wrote nothing at all is what it catches."""
        spec = wh.parse_config({"scheduled_jobs": [
            {"platform": "daily_pipeline", "max_age_days": 1,
             "expected_statuses": ["ok", "success", "degraded", "error"]},
        ]}).scheduled_jobs
        _log(self.conn, [("daily_pipeline", "2026-07-28T11:35:01+00:00",
                          "2026-07-28T14:14:59+00:00", 0, "error",
                          "some_step.py exit 1")])
        self.assertEqual(wh.check_scheduled_jobs(
            self.conn, date(2026, 7, 29), spec), [])
        issues = wh.check_scheduled_jobs(self.conn, date(2026, 7, 30), spec)
        self.assertEqual([i.severity for i in issues], [wh.ERROR])
        self.assertIn("no run in 2 days", issues[0].message)

    def test_example_config_watches_the_daily_pipeline(self) -> None:
        cfg = wh.load_config(wh.HERE / "health.example.json")
        specs = {s.platform: s for s in cfg.scheduled_jobs}
        self.assertIn("error", specs["daily_pipeline"].expected_statuses)


class BackupTests(_Conn):
    """The nightly backup's tolerance and the weekly zip check.

    A reboot can stop the nightly copies for days, and the weekly zip with
    them. Once the nightlies resume, the warehouse_backup row reads green
    again while the newest zip -- the copy small enough to move off the
    machine -- stays weeks old with nothing watching it.
    """

    def _backup(self, day: str, note: str = "", status: str = "ok") -> None:
        msg = (f"65.20 GB -> warehouse-{day}.db (2 kept, 183.1 GB free"
               + (f"; {note}" if note else "") + ")")
        _log(self.conn, [("warehouse_backup", f"{day}T11:00:02+00:00",
                          f"{day}T12:02:15+00:00", 1, status, msg)])

    def test_one_missed_night_is_red_the_morning_after_next(self) -> None:
        self._backup("2026-11-18")
        platforms = {"warehouse_backup":
                     wh.DEFAULT_STATUS_PLATFORMS["warehouse_backup"]}
        self.assertEqual(wh.check_recent_statuses(
            self.conn, date(2026, 11, 19), platforms), [])
        issues = wh.check_recent_statuses(
            self.conn, date(2026, 11, 20), platforms)
        self.assertEqual([i.severity for i in issues], [wh.ERROR])

    def test_a_stale_zip_behind_green_nightlies_is_red(self) -> None:
        self._backup("2026-11-15", "weekly zip warehouse-2026-11-15.db.zip (16.00 GB)")
        self._backup("2026-11-24")
        self._backup("2026-11-25")
        issues = wh.check_backup_zip(self.conn, date(2026, 11, 25))
        self.assertEqual([i.severity for i in issues], [wh.ERROR])
        self.assertIn("10 days old", issues[0].message)

    def test_a_normal_week_is_silent_and_a_skipped_zip_day_is_red(self) -> None:
        self._backup("2026-11-15", "weekly zip warehouse-2026-11-15.db.zip (16.00 GB)")
        self.assertEqual(wh.check_backup_zip(self.conn, date(2026, 11, 22)), [])
        self.assertEqual(len(wh.check_backup_zip(self.conn, date(2026, 11, 23))), 1)

    def test_a_failed_zip_does_not_count(self) -> None:
        self._backup("2026-11-15", "weekly zip warehouse-2026-11-15.db.zip (16.00 GB)")
        self._backup("2026-11-22", "weekly zip FAILED: OSError: disk full", "degraded")
        issues = wh.check_backup_zip(self.conn, date(2026, 11, 23))
        self.assertIn("(2026-11-15;", issues[0].message)

    def test_a_first_zip_that_failed_is_red(self) -> None:
        self._backup("2026-11-22", "weekly zip FAILED: OSError: disk full", "degraded")
        issues = wh.check_backup_zip(self.conn, date(2026, 11, 22))
        self.assertEqual([i.severity for i in issues], [wh.ERROR])
        self.assertIn("never recorded a verified one", issues[0].message)

    def test_a_zip_whose_rotation_failed_still_counts(self) -> None:
        """It verified; only the OLD zip could not be removed."""
        self._backup("2026-11-22", "weekly zip warehouse-2026-11-22.db.zip (16.00 GB); "
                     "zip rotation FAILED: could not remove x", "degraded")
        self.assertEqual(wh.check_backup_zip(self.conn, date(2026, 11, 23)), [])

    def test_silent_when_zips_were_never_used(self) -> None:
        self.assertEqual(wh.check_backup_zip(self.conn, date(2026, 11, 25)), [])
        self._backup("2026-11-24")
        self.assertEqual(wh.check_backup_zip(self.conn, date(2026, 11, 25)), [])

    def test_collect_issues_runs_it_and_disable_drops_it(self) -> None:
        self._backup("2026-11-01", "weekly zip warehouse-2026-11-01.db.zip (16.00 GB)")
        self._backup("2026-11-25")
        bare = {"status_platforms": {}, "freshness": [], "volume": [],
                "snapshot_tables": [], "date_series": []}
        now = datetime(2026, 11, 25, 9)
        checks = [i.check for i in wh.collect_issues(
            self.conn, now, wh.parse_config(bare))]
        self.assertIn("backup_zip", checks)
        checks = [i.check for i in wh.collect_issues(
            self.conn, now, wh.parse_config({**bare, "disable": ["backup_zip"]}))]
        self.assertNotIn("backup_zip", checks)

    def test_note_format_matches_backup_db(self) -> None:
        """The check reads backup_db.compressed_copy's message text; if that
        wording changes, this must change with it."""
        import inspect

        import backup_db
        src = inspect.getsource(backup_db.compressed_copy)
        self.assertIn('f"weekly zip {final.name}', src)
        self.assertIn('f"weekly zip FAILED:', src)


class ExitCodeTests(unittest.TestCase):
    def test_only_error_returns_nonzero(self) -> None:
        """DEGRADED must not drive the exit code."""
        self.assertEqual(wh.exit_code([wh.Issue(wh.DEGRADED, "x", "")]), 0)
        self.assertEqual(wh.exit_code([wh.Issue(wh.WARN, "x", "")]), 0)
        self.assertEqual(wh.exit_code([wh.Issue(wh.ERROR, "x", "")]), 1)
        self.assertEqual(wh.exit_code([wh.Issue(wh.ERROR, "x", "")], report_only=True), 0)
        self.assertEqual(wh.exit_code([wh.Issue(wh.WARN, "x", "")],
                                      warnings_as_errors=True), 1)
        self.assertGreater(wh.SEVERITY_RANK[wh.ERROR],
                           wh.SEVERITY_RANK[wh.DEGRADED])
        self.assertGreater(wh.SEVERITY_RANK[wh.DEGRADED],
                           wh.SEVERITY_RANK[wh.WARN])

    def test_main_against_a_temp_warehouse(self) -> None:
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(db, "DB_PATH", Path(folder) / "w.db"):
            db.init_db()
            db.log_sync("meta", db.now(), 0, "error", "token expired")
            missing = Path(folder) / "none.json"
            self.assertEqual(wh.main(["--config", str(missing)]), 1)

    def test_main_on_a_missing_database_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(db, "DB_PATH", Path(folder) / "absent.db"):
            self.assertEqual(wh.main([]), 1)
            self.assertFalse((Path(folder) / "absent.db").exists(),
                             "a health check must never create the database")



class LoggingSinceTests(_Conn):
    """A job declared before its first scheduled run is silent until that run
    is due, then red like any other job that never logged."""

    def test_a_new_job_is_silent_until_its_first_run_is_due(self) -> None:
        spec = wh.ScheduledJobSpec("monthly_x", 33, logging_since=date(2026, 3, 1))
        self.assertEqual(wh.check_scheduled_jobs(self.conn, date(2026, 4, 3), (spec,)), [])
        late = wh.check_scheduled_jobs(self.conn, date(2026, 4, 4), (spec,))
        self.assertEqual([i.severity for i in late], [wh.ERROR])
        self.assertIn("has ever been written", late[0].message)

    def test_a_logged_error_is_red_even_in_the_grace_window(self) -> None:
        spec = wh.ScheduledJobSpec("report_x", 1, logging_since=date(2026, 3, 1))
        _log(self.conn, [_run("report_x", "2026-03-02", "error", 0, "upload reset")])
        issues = wh.check_scheduled_jobs(self.conn, date(2026, 3, 2), (spec,))
        self.assertEqual([i.severity for i in issues], [wh.ERROR])
        self.assertIn("upload reset", issues[0].message)

    def test_config_accepts_an_iso_date_and_rejects_garbage(self) -> None:
        cfg = wh.parse_config({"scheduled_jobs": [
            {"platform": "x", "max_age_days": 8, "logging_since": "2026-03-01"}]})
        self.assertEqual(cfg.scheduled_jobs[0].logging_since, date(2026, 3, 1))
        with self.assertRaises(wh.ConfigError):
            wh.parse_config({"scheduled_jobs": [
                {"platform": "x", "max_age_days": 8, "logging_since": "soon"}]})


class RunLoggedTests(unittest.TestCase):
    """warehouse.db.run_logged turns a script's exit into one sync_log row."""

    def _run(self, main, *args, argv=("prog",)):
        rows = []
        with patch.object(db, "log_sync", side_effect=lambda *a: rows.append(a)),                 patch("sys.argv", list(argv)):
            try:
                rc = db.run_logged("job_x", main, *args)
            except Exception as e:  # noqa: BLE001
                rc = e
        return rc, rows

    def test_zero_and_none_are_ok(self) -> None:
        for result in (0, None):
            rc, rows = self._run(lambda r=result: r)
            self.assertEqual(rc, 0)
            self.assertEqual((rows[0][0], rows[0][3]), ("job_x", "ok"))

    def test_nonzero_exit_is_error_and_keeps_its_code(self) -> None:
        rc, rows = self._run(lambda: 3)
        self.assertEqual(rc, 3)
        self.assertEqual((rows[0][3], rows[0][4]), ("error", "exit 3"))

    def test_sys_exit_inside_main_is_read(self) -> None:
        def main():
            raise SystemExit(1)
        rc, rows = self._run(main)
        self.assertEqual((rc, rows[0][3]), (1, "error"))

    def test_an_exception_is_logged_then_reraised(self) -> None:
        def main():
            raise ConnectionResetError("connection reset by peer")
        rc, rows = self._run(main)
        self.assertIsInstance(rc, ConnectionResetError)
        self.assertEqual(rows[0][3], "error")
        self.assertIn("connection reset", rows[0][4])

    def test_args_are_passed_through(self) -> None:
        rc, rows = self._run(lambda a, b: 0 if (a, b) == (1, 2) else 9, 1, 2)
        self.assertEqual((rc, rows[0][3]), (0, "ok"))

    def test_help_is_not_logged(self) -> None:
        rc, rows = self._run(lambda: 0, argv=("prog", "--help"))
        self.assertEqual((rc, rows), (0, []))

    def test_a_failed_log_write_does_not_change_the_exit_code(self) -> None:
        with patch.object(db, "log_sync",
                          side_effect=sqlite3.OperationalError("database is locked")),                 patch("sys.argv", ["prog"]):
            self.assertEqual(db.run_logged("job_x", lambda: 0), 0)
            self.assertEqual(db.run_logged("job_x", lambda: 2), 2)


if __name__ == "__main__":
    unittest.main()
