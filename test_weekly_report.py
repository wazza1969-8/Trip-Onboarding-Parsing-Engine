"""
Automated tests for the Weekly Report reporting-period feature:
  - the timezone-aware period/cutoff business rules in backend.py
  - server-side enforcement of the edit-cutoff in upsert_weekly_report()
  - the legacy-period-format data migration
  - the shared Period dropdown in app.py (default selection, session
    persistence, empty-period display)

Run with:
    pip install pytest
    pytest test_weekly_report.py -v

or directly:
    python3 test_weekly_report.py

All backend tests pass an explicit `now`/`tz` into the functions under
test rather than relying on the real clock, so they're deterministic
regardless of when they're run.
"""
import cmath
import math
import os
import re
import sqlite3
import struct
import tempfile
import unittest
import wave
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import backend
import tools.generate_jingle_bells as jingle_bells

TZ = ZoneInfo("America/Denver")


def dt(y, m, d, h=12, mi=0, s=0):
    return datetime(y, m, d, h, mi, s, tzinfo=TZ)


# ---------------------------------------------------------------------------
# Pure period/timezone math -- no database involved.
# ---------------------------------------------------------------------------
class PeriodMathTests(unittest.TestCase):
    def test_current_period_monday_mid_week(self):
        # Aug 31, 2026 is a Monday; Sep 3 falls in the same Mon-Sun period.
        self.assertEqual(backend.current_period_monday(TZ, dt(2026, 9, 3)), date(2026, 8, 31))

    def test_current_period_monday_on_sunday(self):
        # The period's own Sunday still belongs to that period.
        self.assertEqual(backend.current_period_monday(TZ, dt(2026, 9, 6, 23, 30)), date(2026, 8, 31))

    def test_available_periods_five_rolling_weeks(self):
        periods = backend.available_periods(TZ, dt(2026, 8, 31))
        self.assertEqual(
            periods,
            [
                date(2026, 8, 17), date(2026, 8, 24), date(2026, 8, 31),
                date(2026, 9, 7), date(2026, 9, 14),
            ],
        )

    def test_period_id_roundtrip(self):
        monday = date(2026, 8, 31)
        pid = backend.period_id_from_monday(monday)
        self.assertEqual(pid, "2026-08-31")
        self.assertEqual(backend.monday_from_period_id(pid), monday)

    def test_monday_from_period_id_accepts_legacy_iso_week_format(self):
        self.assertEqual(backend.monday_from_period_id("2026-W36"), date(2026, 8, 31))

    def test_format_period_label_same_month(self):
        # Label is now just that period's Wednesday date, not a Mon-Sun
        # range -- Aug 17, 2026 (Mon) + 2 days = Aug 19.
        self.assertEqual(backend.format_period_label(date(2026, 8, 17)), "Aug 19, 2026")

    def test_format_period_label_month_boundary(self):
        # Aug 31, 2026 (Mon) + 2 days = Sep 2.
        self.assertEqual(backend.format_period_label(date(2026, 8, 31)), "Sep 2, 2026")

    def test_format_period_label_current_suffix(self):
        self.assertEqual(
            backend.format_period_label(date(2026, 8, 31), is_current=True),
            "Sep 2, 2026 — Current",
        )

    def test_format_period_label_no_leading_zero_on_day(self):
        label = backend.format_period_label(date(2026, 9, 7))
        self.assertNotIn("09", label)
        self.assertIn("Sep 9", label)

    def test_year_end_transition_label(self):
        # Dec 28, 2026 is a Monday; its Wednesday (Dec 30, 2026) is still
        # the same year, so this no longer crosses a year boundary now
        # that the label is a single Wednesday date rather than a range.
        self.assertEqual(date(2026, 12, 28).weekday(), 0)
        label = backend.format_period_label(date(2026, 12, 28))
        self.assertEqual(label, "Dec 30, 2026")

    def test_year_end_transition_available_periods(self):
        periods = backend.available_periods(TZ, dt(2026, 12, 28))
        self.assertEqual(periods[0], date(2026, 12, 14))
        self.assertEqual(periods[-1], date(2027, 1, 11))
        self.assertEqual(periods[-1].year, 2027)

    def test_month_end_transition_available_periods(self):
        periods = backend.available_periods(TZ, dt(2026, 8, 31))
        self.assertIn(date(2026, 8, 31), periods)
        self.assertEqual(backend.format_period_label(date(2026, 8, 31)), "Sep 2, 2026")

    def test_period_label_is_the_wednesday_date_not_a_range(self):
        """The compiled report header and email subject must show the same
        single date the Period dropdown shows -- not a Mon-Sun range."""
        label = backend.period_label("2026-09-21")
        self.assertEqual(label, "Sep 23, 2026")
        self.assertNotIn("Week of", label)
        self.assertNotIn("-", label)

    def test_period_label_matches_the_dropdown_label_exactly(self):
        """These two are shown side by side -- the dropdown says which
        period is being compiled, the report header says which period was
        compiled. If they ever disagree, one of them is lying."""
        for monday in (date(2026, 8, 31), date(2026, 9, 21), date(2026, 12, 28)):
            period = backend.period_id_from_monday(monday)
            self.assertEqual(
                backend.period_label(period),
                backend.format_period_label(monday),
                f"header and dropdown disagree for {monday}")

    def test_period_label_crosses_month_boundary_on_the_wednesday(self):
        # Mon 31 Aug 2026 -> Wed 2 Sep 2026: the label follows the
        # Wednesday into the new month.
        self.assertEqual(backend.period_label("2026-08-31"), "Sep 2, 2026")

    def test_period_label_accepts_legacy_iso_week_identifier(self):
        legacy = backend.period_label("2026-W39")
        self.assertEqual(legacy, backend.period_label("2026-09-21"))

    def test_period_label_returns_unparseable_input_unchanged(self):
        self.assertEqual(backend.period_label("not-a-period"), "not-a-period")

    def test_compiled_report_header_shows_the_wednesday_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            backend.upsert_weekly_report(
                "Aaron Aardvark", "2026-09-21", {"highlights": "Something happened"},
                db_path=db, now=dt(2026, 9, 23, 10, 0))
            text = backend.compile_weekly_report_text("2026-09-21", db_path=db)
        self.assertIn("WEEKLY TEAM REPORT -- Sep 23, 2026", text)
        self.assertNotIn("Week of", text)

    def test_dst_transition_cutoff_stays_local_2359(self):
        # Find an actual DST transition in America/Denver by scanning
        # forward through the year, instead of hardcoding a date that
        # could be wrong for a given year's DST rules.
        prev_offset = None
        transition_day = None
        d = date(2026, 1, 2)
        while d.year == 2026:
            offset = datetime(d.year, d.month, d.day, 12, tzinfo=TZ).utcoffset()
            if prev_offset is not None and offset != prev_offset:
                transition_day = d
                break
            prev_offset = offset
            d += timedelta(days=1)
        self.assertIsNotNone(transition_day, "expected a DST transition somewhere in 2026")

        # A period whose grace-day Monday cutoff lands in the same week
        # as the transition -- confirm edit_cutoff() still resolves to
        # 23:59:59 local wall-clock time (zoneinfo handles the actual
        # UTC-offset shift), not a UTC-shifted hour.
        grace_monday = transition_day - timedelta(days=transition_day.weekday())
        period_monday = grace_monday - timedelta(weeks=1)
        cutoff = backend.edit_cutoff(period_monday, TZ)
        self.assertEqual((cutoff.hour, cutoff.minute, cutoff.second), (23, 59, 59))
        self.assertEqual(cutoff.tzinfo, TZ)


# ---------------------------------------------------------------------------
# is_period_editable() -- the acceptance-criteria scenarios, by name.
# ---------------------------------------------------------------------------
class EditabilityTests(unittest.TestCase):
    def setUp(self):
        self.current_monday = date(2026, 8, 31)  # a Monday

    def test_sunday_before_period_ends_is_editable(self):
        now = dt(2026, 9, 6, 22, 0)  # Sunday night, still inside the current period
        self.assertTrue(backend.is_period_editable(self.current_monday, TZ, now))

    def test_monday_during_grace_period_is_editable(self):
        previous_monday = date(2026, 8, 24)  # period that ended Aug 30
        now = dt(2026, 8, 31, 9, 0)  # grace-day Monday morning
        self.assertTrue(backend.is_period_editable(previous_monday, TZ, now))

    def test_monday_grace_period_last_second_is_editable(self):
        previous_monday = date(2026, 8, 24)
        now = dt(2026, 8, 31, 23, 59, 58)
        self.assertTrue(backend.is_period_editable(previous_monday, TZ, now))

    def test_tuesday_after_grace_period_is_locked(self):
        previous_monday = date(2026, 8, 24)
        now = dt(2026, 9, 1, 0, 0, 1)  # just after the Monday cutoff
        self.assertFalse(backend.is_period_editable(previous_monday, TZ, now))

    def test_current_period_always_editable(self):
        for now in (dt(2026, 8, 31, 0, 1), dt(2026, 9, 3, 15, 0), dt(2026, 9, 6, 23, 59)):
            self.assertTrue(backend.is_period_editable(self.current_monday, TZ, now))

    def test_both_displayed_future_periods_editable(self):
        now = dt(2026, 8, 31, 12, 0)
        for offset in (1, 2):
            self.assertTrue(
                backend.is_period_editable(self.current_monday + timedelta(weeks=offset), TZ, now)
            )

    def test_both_displayed_past_periods_locked_on_a_normal_day(self):
        now = dt(2026, 9, 2, 12, 0)  # a Wednesday, well past any grace day
        for offset in (1, 2):
            self.assertFalse(
                backend.is_period_editable(self.current_monday - timedelta(weeks=offset), TZ, now)
            )

    def test_period_outside_rolling_window_never_editable_future(self):
        now = dt(2026, 8, 31, 12, 0)
        self.assertFalse(
            backend.is_period_editable(self.current_monday + timedelta(weeks=3), TZ, now)
        )

    def test_period_outside_rolling_window_never_editable_past(self):
        now = dt(2026, 8, 31, 12, 0)
        self.assertFalse(
            backend.is_period_editable(self.current_monday - timedelta(weeks=3), TZ, now)
        )


# ---------------------------------------------------------------------------
# Server-side write enforcement, duplicate prevention, ownership
# isolation, empty-period reads, and readability of locked reports.
# ---------------------------------------------------------------------------
class BackendWriteTests(unittest.TestCase):
    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db_path = path
        self.values = {key: "" for key, _ in backend.WEEKLY_REPORT_CATEGORIES}
        self.values["highlights"] = "Did a thing"

    def tearDown(self):
        os.remove(self.db_path)

    def test_current_period_write_succeeds(self):
        period_id = backend.period_id_from_monday(date(2026, 8, 31))
        backend.upsert_weekly_report(
            "Alice", period_id, self.values, db_path=self.db_path, tz=TZ, now=dt(2026, 9, 2, 10, 0)
        )
        row = backend.get_weekly_report("Alice", period_id, db_path=self.db_path)
        self.assertIsNotNone(row)
        self.assertEqual(row["highlights"], "Did a thing")

    def test_backend_rejects_write_after_cutoff_stale_browser(self):
        # Simulates a browser tab left open past the deadline: the
        # period was editable when the page loaded, but server time at
        # the moment of the actual write is past the cutoff.
        period_id = backend.period_id_from_monday(date(2026, 8, 24))
        with self.assertRaises(backend.PeriodLockedError):
            backend.upsert_weekly_report(
                "Alice", period_id, self.values, db_path=self.db_path, tz=TZ,
                now=dt(2026, 9, 1, 0, 0, 1),
            )
        self.assertIsNone(backend.get_weekly_report("Alice", period_id, db_path=self.db_path))

    def test_grace_day_write_still_succeeds(self):
        period_id = backend.period_id_from_monday(date(2026, 8, 24))
        backend.upsert_weekly_report(
            "Alice", period_id, self.values, db_path=self.db_path, tz=TZ, now=dt(2026, 8, 31, 20, 0)
        )
        self.assertIsNotNone(backend.get_weekly_report("Alice", period_id, db_path=self.db_path))

    def test_duplicate_report_prevention_updates_in_place(self):
        period_id = backend.period_id_from_monday(date(2026, 8, 31))
        now = dt(2026, 9, 1, 10, 0)
        backend.upsert_weekly_report("Alice", period_id, self.values, db_path=self.db_path, tz=TZ, now=now)
        updated_values = dict(self.values, highlights="Updated thing")
        backend.upsert_weekly_report("Alice", period_id, updated_values, db_path=self.db_path, tz=TZ, now=now)
        rows = backend.list_weekly_reports_for_period(period_id, db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["highlights"], "Updated thing")

    def test_existing_ownership_rule_writing_as_one_submitter_does_not_touch_another(self):
        period_id = backend.period_id_from_monday(date(2026, 8, 31))
        now = dt(2026, 9, 1, 10, 0)
        backend.upsert_weekly_report("Alice", period_id, self.values, db_path=self.db_path, tz=TZ, now=now)
        bob_values = dict(self.values, highlights="Bob's own update")
        backend.upsert_weekly_report("Bob", period_id, bob_values, db_path=self.db_path, tz=TZ, now=now)

        alice_row = backend.get_weekly_report("Alice", period_id, db_path=self.db_path)
        bob_row = backend.get_weekly_report("Bob", period_id, db_path=self.db_path)
        self.assertEqual(alice_row["highlights"], "Did a thing")
        self.assertEqual(bob_row["highlights"], "Bob's own update")

        rows = backend.list_weekly_reports_for_period(period_id, db_path=self.db_path)
        self.assertEqual(len(rows), 2)

    def test_empty_period_returns_no_rows(self):
        period_id = backend.period_id_from_monday(date(2026, 9, 14))
        self.assertEqual(backend.list_weekly_reports_for_period(period_id, db_path=self.db_path), [])

    def test_locked_report_remains_readable(self):
        # "Locked" only blocks new writes -- a report submitted while a
        # period was still open must remain readable after it locks.
        period_id = backend.period_id_from_monday(date(2026, 8, 24))
        backend.upsert_weekly_report(
            "Alice", period_id, self.values, db_path=self.db_path, tz=TZ, now=dt(2026, 8, 28, 10, 0)
        )
        # "Now" has since moved well past the cutoff -- reads take no
        # `now`/editability argument at all, so this alone proves reads
        # aren't gated by the lock.
        row = backend.get_weekly_report("Alice", period_id, db_path=self.db_path)
        self.assertIsNotNone(row)
        self.assertEqual(row["highlights"], "Did a thing")


# ---------------------------------------------------------------------------
# Legacy period-format migration.
# ---------------------------------------------------------------------------
class MigrationTests(unittest.TestCase):
    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db_path = path

    def tearDown(self):
        os.remove(self.db_path)

    def test_legacy_iso_week_period_migrates_to_monday_date(self):
        # Simulate a pre-migration row written by an older version of
        # this app, which stored period as "YYYY-Www".
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """CREATE TABLE weekly_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT, submitter TEXT NOT NULL,
                period TEXT NOT NULL, highlights TEXT, opportunities TEXT,
                watch_items TEXT, upcoming_events TEXT, other TEXT,
                submitted_at TEXT, updated_at TEXT, UNIQUE(submitter, period)
            )"""
        )
        conn.execute(
            "INSERT INTO weekly_reports (submitter, period, highlights, submitted_at, updated_at) "
            "VALUES ('Alice', '2026-W36', 'legacy content', "
            "'2026-09-01T00:00:00+00:00', '2026-09-01T00:00:00+00:00')"
        )
        conn.commit()
        conn.close()

        # Any normal backend call opens a connection via get_conn(),
        # which runs the migration as a side effect.
        row = backend.get_weekly_report("Alice", "2026-08-31", db_path=self.db_path)
        self.assertIsNotNone(row, "expected the legacy period to be migrated to 2026-08-31")
        self.assertEqual(row["highlights"], "legacy content")
        self.assertIsNone(backend.get_weekly_report("Alice", "2026-W36", db_path=self.db_path))

    def test_migration_is_idempotent(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """CREATE TABLE weekly_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT, submitter TEXT NOT NULL,
                period TEXT NOT NULL, highlights TEXT, opportunities TEXT,
                watch_items TEXT, upcoming_events TEXT, other TEXT,
                submitted_at TEXT, updated_at TEXT, UNIQUE(submitter, period)
            )"""
        )
        conn.execute(
            "INSERT INTO weekly_reports (submitter, period, highlights, submitted_at, updated_at) "
            "VALUES ('Alice', '2026-W36', 'x', 'now', 'now')"
        )
        conn.commit()
        conn.close()

        backend.get_conn(self.db_path).close()
        backend.get_conn(self.db_path).close()  # run the migration again
        rows = backend.list_weekly_reports_for_period("2026-08-31", db_path=self.db_path)
        self.assertEqual(len(rows), 1)


# ---------------------------------------------------------------------------
# format_timestamp_multi_tz: London / US Eastern / US Pacific, each via its
# real IANA zone so DST is handled correctly for the timestamp's own date,
# not just whatever offset happens to be in effect when the test runs.
# ---------------------------------------------------------------------------
class MultiTimezoneDisplayTests(unittest.TestCase):
    def test_missing_value_returns_three_em_dashes(self):
        self.assertEqual(backend.format_timestamp_multi_tz(None), ["—", "—", "—"])

    def test_malformed_value_falls_back_to_raw_string(self):
        self.assertEqual(backend.format_timestamp_multi_tz("not-a-date"), ["not-a-date"] * 3)

    def test_summer_instant_uses_bst_edt_pdt(self):
        # 2026-07-15 18:00 UTC -- UK on BST (+1), US East on EDT (-4), US West on PDT (-7).
        lines = backend.format_timestamp_multi_tz("2026-07-15T18:00:00+00:00")
        self.assertEqual(lines, [
            "London: Jul 15, 2026 07:00 PM",
            "US Eastern: Jul 15, 2026 02:00 PM",
            "US Pacific: Jul 15, 2026 11:00 AM",
        ])

    def test_winter_instant_uses_gmt_est_pst(self):
        # 2026-01-15 18:00 UTC -- UK on GMT (+0), US East on EST (-5), US West on PST (-8).
        lines = backend.format_timestamp_multi_tz("2026-01-15T18:00:00+00:00")
        self.assertEqual(lines, [
            "London: Jan 15, 2026 06:00 PM",
            "US Eastern: Jan 15, 2026 01:00 PM",
            "US Pacific: Jan 15, 2026 10:00 AM",
        ])

    def test_naive_iso_string_assumed_utc(self):
        # No offset in the string (matches _now()'s own output format
        # for legacy rows) -- must still be treated as UTC, not local.
        lines = backend.format_timestamp_multi_tz("2026-07-15T18:00:00")
        self.assertEqual(lines[0], "London: Jul 15, 2026 07:00 PM")


# ---------------------------------------------------------------------------
# UI: default period selection, session persistence, empty state.
# Requires streamlit's AppTest harness.
# ---------------------------------------------------------------------------
try:
    from streamlit.testing.v1 import AppTest
    _APPTEST_AVAILABLE = True
except ImportError:
    _APPTEST_AVAILABLE = False


@unittest.skipUnless(_APPTEST_AVAILABLE, "streamlit.testing.v1.AppTest not available")
class UITests(unittest.TestCase):
    """These exercise app.py's real Streamlit script via AppTest. Every
    backend.py function's `db_path` parameter defaults to the module-
    level DB_PATH *at function-definition time* (a Python late-binding
    gotcha), so reassigning backend.DB_PATH after import does not
    redirect app.py's internal calls to a temp file -- app.py always
    calls backend functions without an explicit db_path, so it always
    hits the real default database. Isolation is done here by clearing
    the relevant tables in that real database before and after each
    test instead of swapping the file."""

    def setUp(self):
        self._clear_weekly_report_tables()

    def tearDown(self):
        self._clear_weekly_report_tables()

    @staticmethod
    def _clear_weekly_report_tables():
        conn = backend.get_conn(backend.DB_PATH)
        conn.execute("DELETE FROM weekly_reports")
        conn.execute("DELETE FROM report_team_members")
        conn.execute("DELETE FROM report_recipients")
        conn.commit()
        conn.close()

    def _open_weekly_report(self):
        at = AppTest.from_file("app.py")
        at.run(timeout=30)
        at.button(key="select_Weekly Report").click().run(timeout=30)
        return at

    def test_default_dropdown_selection_is_current_period(self):
        at = self._open_weekly_report()
        self.assertFalse(at.exception)
        period_select = at.selectbox(key="wr_selected_period")
        self.assertEqual(period_select.value, backend.current_period())

    def test_dropdown_has_exactly_five_options(self):
        at = self._open_weekly_report()
        self.assertEqual(len(at.selectbox(key="wr_selected_period").options), 5)

    def test_user_selection_persists_across_a_rerender(self):
        at = self._open_weekly_report()
        options = at.selectbox(key="wr_selected_period").options  # display labels
        at.selectbox(key="wr_selected_period").set_value(options[0]).run(timeout=30)
        selected_after_change = at.selectbox(key="wr_selected_period").value

        # An unrelated rerender (opening the team-manager panel) must
        # not reset the period selection back to the default.
        at.button(key="toggle_team_manager").click().run(timeout=30)
        self.assertFalse(at.exception)
        self.assertEqual(at.selectbox(key="wr_selected_period").value, selected_after_change)
        self.assertNotEqual(selected_after_change, backend.current_period())

    def _add_team_member(self, at, name):
        at.button(key="toggle_team_manager").click().run(timeout=30)
        at.text_input(key="new_team_member_name").set_value(name).run(timeout=30)
        at.button(key="add_team_member_btn").click().run(timeout=30)
        self.assertFalse(at.exception)
        return at

    def test_submitter_selectbox_starts_blank_not_defaulted(self):
        # Regression test: "Your name" must never silently default to
        # whichever team member happens to sort first -- that let people
        # submit a report under someone else's name without noticing.
        # It must start unselected, and the form must not appear (nor
        # should any name be assumed) until the person actively picks
        # their own name.
        at = self._open_weekly_report()
        at = self._add_team_member(at, "Aaron Aardvark")  # deliberately sorts first
        self.assertFalse(at.exception)

        submitter_box = at.selectbox(key="wr_submitter")
        self.assertIsNone(submitter_box.value)

        info_texts = " ".join(i.value for i in at.info)
        self.assertIn("Select your name above", info_texts)
        # The bullet-entry form (an "Add entry" button in the shared
        # render_editable_report_form) must not be showing yet either.
        self.assertFalse(any("add entry" in b.label.lower() for b in at.button))

        # Once a name is actually picked, the form appears as normal.
        at.selectbox(key="wr_submitter").set_value("Aaron Aardvark").run(timeout=30)
        self.assertFalse(at.exception)
        self.assertEqual(at.selectbox(key="wr_submitter").value, "Aaron Aardvark")

    def test_empty_period_shows_helpful_message_in_view_all_reports(self):
        at = self._open_weekly_report()
        at = self._add_team_member(at, "Test Person")
        info_texts = " ".join(i.value for i in at.info)
        self.assertIn("No reports have been submitted yet for this period.", info_texts)

    def test_view_all_reports_shows_all_three_timezones(self):
        at = self._open_weekly_report()
        at = self._add_team_member(at, "Tz Person")
        at.selectbox(key="wr_submitter").set_value("Tz Person").run(timeout=30)
        backend.upsert_weekly_report(
            "Tz Person", backend.current_period(), {"highlights": "hello"}
        )
        at.run(timeout=30)
        self.assertFalse(at.exception)

        caption_texts = [c.value for c in at.caption]
        self.assertTrue(any(t.startswith("London: ") for t in caption_texts))
        self.assertTrue(any(t.startswith("US Eastern: ") for t in caption_texts))
        self.assertTrue(any(t.startswith("US Pacific: ") for t in caption_texts))

    def test_locked_report_is_viewable_not_editable(self):
        at = self._open_weekly_report()
        at = self._add_team_member(at, "Locked Person")

        # Seed a report directly for the "two weeks back" period, as if
        # it had been submitted while that period was still open. That
        # period is genuinely in the past relative to real wall-clock
        # time, so it's already locked right now -- no time injection
        # needed to exercise the UI's locked/read-only path for real.
        two_weeks_back_monday = backend.available_periods()[0]
        period_id = backend.period_id_from_monday(two_weeks_back_monday)
        values = {key: "" for key, _ in backend.WEEKLY_REPORT_CATEGORIES}
        values["highlights"] = "Locked content"
        backend.upsert_weekly_report(
            "Locked Person", period_id, values,
            now=datetime.combine(
                two_weeks_back_monday, datetime.min.time(), tzinfo=backend.get_business_timezone()
            ),
        )
        self.assertFalse(backend.is_period_editable(two_weeks_back_monday))  # sanity check

        options = at.selectbox(key="wr_selected_period").options
        at.selectbox(key="wr_selected_period").set_value(options[0]).run(timeout=30)
        self.assertFalse(at.exception)

        # Submit My Report tab: read-only content + lock notice, no
        # Submit button for this locked period.
        at.selectbox(key="wr_submitter").set_value("Locked Person").run(timeout=30)
        self.assertFalse(at.exception)
        markdown_texts = " ".join(m.value for m in at.markdown)
        self.assertIn("Locked content", markdown_texts)
        info_texts = " ".join(i.value for i in at.info)
        self.assertIn("locked on", info_texts)
        self.assertFalse(any(w.key == "wr_submit_btn" for w in at.button))

        # View All Reports tab: this person's action must be "View",
        # never "Edit", once the period is locked.
        self.assertTrue(any(b.key == "wrview_view_btn_0" for b in at.button))
        self.assertFalse(any(b.key == "wrview_edit_btn_0" for b in at.button))


# ---------------------------------------------------------------------------
# Landing screen: DISABLED_TASKS ("on hold" tiles) -- not specific to the
# Weekly Report feature, but this is app.py's general landing-screen UI
# test file. Flight Planning Parsing is the current member of
# DISABLED_TASKS; these tests would apply to any task added to it.
# ---------------------------------------------------------------------------
@unittest.skipUnless(_APPTEST_AVAILABLE, "streamlit.testing.v1.AppTest not available")
class DisabledTaskTests(unittest.TestCase):
    def test_disabled_tile_renders_with_on_hold_banner(self):
        at = AppTest.from_file("app.py")
        at.run(timeout=30)
        self.assertFalse(at.exception)
        markdown_texts = " ".join(m.value for m in at.markdown)
        self.assertIn("Getting It Done", markdown_texts)
        self.assertIn("Flight Planning Parsing", markdown_texts)

    def test_disabled_tile_select_button_is_disabled(self):
        at = AppTest.from_file("app.py")
        at.run(timeout=30)
        self.assertFalse(at.exception)
        select_btn = next(b for b in at.button if b.key == "select_Flight Planning Parsing")
        self.assertTrue(select_btn.disabled)

    def test_enabled_tiles_select_buttons_are_not_disabled(self):
        # Sanity check alongside the above -- disabling Flight Planning
        # Parsing must not have disabled the other tiles too.
        at = AppTest.from_file("app.py")
        at.run(timeout=30)
        self.assertFalse(at.exception)
        for key in ("select_Trip Preference Parsing", "select_Weekly Report"):
            select_btn = next(b for b in at.button if b.key == key)
            self.assertFalse(select_btn.disabled)

    def test_forced_disabled_task_returns_to_landing_screen(self):
        # A stale or forced st.session_state["task"] pointing at a
        # disabled task must not keep showing that task's screen --
        # the router re-check sends it back to the landing screen on
        # the very next rerun, same as it already does for Document
        # Repository when permission is lost mid-session.
        at = AppTest.from_file("app.py")
        at.session_state["task"] = "Flight Planning Parsing"
        at.run(timeout=30)
        self.assertFalse(at.exception)
        self.assertIsNone(at.session_state["task"])
        self.assertTrue(any(h.value == "What would you like to do?" for h in at.subheader))


@unittest.skipUnless(_APPTEST_AVAILABLE, "streamlit.testing.v1.AppTest not available")
class HolidayThemeTests(unittest.TestCase):
    """The landing screen's seasonal "Happy Holidays" banner + CSS
    snow (app.py's HOLIDAY_THEME_* constants and _holiday_theme_is_active()).
    Every test here pins st.session_state["_test_today"] explicitly --
    never relying on the real wall-clock date -- so these pass whether
    they're run in December or in June."""

    HEADLINE = "Happy Holidays"
    SNOW_MARKER = "holiday-snow-layer"
    IN_WINDOW_DATE = date(2025, 12, 25)
    OUT_OF_WINDOW_DATE = date(2025, 6, 15)

    @staticmethod
    def _markdown_texts(at):
        return " ".join(m.value for m in at.markdown)

    def test_headline_and_snow_appear_when_active(self):
        at = AppTest.from_file("app.py")
        at.session_state["_test_today"] = self.IN_WINDOW_DATE
        at.run(timeout=30)
        self.assertFalse(at.exception)
        texts = self._markdown_texts(at)
        self.assertIn(self.HEADLINE, texts)
        self.assertIn(self.SNOW_MARKER, texts)

    def test_absent_when_disabled_even_inside_window(self):
        at = AppTest.from_file("app.py")
        at.session_state["_test_holiday_enabled"] = False
        at.session_state["_test_today"] = self.IN_WINDOW_DATE
        at.run(timeout=30)
        self.assertFalse(at.exception)
        texts = self._markdown_texts(at)
        self.assertNotIn(self.HEADLINE, texts)
        self.assertNotIn(self.SNOW_MARKER, texts)

    def test_absent_outside_window_even_when_enabled(self):
        at = AppTest.from_file("app.py")
        at.session_state["_test_holiday_enabled"] = True
        at.session_state["_test_today"] = self.OUT_OF_WINDOW_DATE
        at.run(timeout=30)
        self.assertFalse(at.exception)
        texts = self._markdown_texts(at)
        self.assertNotIn(self.HEADLINE, texts)
        self.assertNotIn(self.SNOW_MARKER, texts)

    def test_window_wraps_the_new_year(self):
        # HOLIDAY_THEME_START = (11, 28), HOLIDAY_THEME_END = (1, 2) --
        # the window spans the new year, so "in window" is "on/after
        # Nov 28 OR on/before Jan 2", not a plain START<=today<=END range.
        cases = [
            (date(2025, 12, 25), True),   # well inside, pre-new-year side
            (date(2026, 1, 1), True),     # well inside, post-new-year side
            (date(2026, 1, 2), True),     # end boundary, inclusive
            (date(2026, 1, 3), False),    # one day past the end boundary
            (date(2025, 11, 27), False),  # one day before the start boundary
            (date(2025, 11, 28), True),   # start boundary, inclusive
        ]
        for today, expected_active in cases:
            with self.subTest(today=today):
                at = AppTest.from_file("app.py")
                at.session_state["_test_holiday_enabled"] = True
                at.session_state["_test_today"] = today
                at.run(timeout=30)
                self.assertFalse(at.exception)
                texts = self._markdown_texts(at)
                if expected_active:
                    self.assertIn(self.HEADLINE, texts)
                    self.assertIn(self.SNOW_MARKER, texts)
                else:
                    self.assertNotIn(self.HEADLINE, texts)
                    self.assertNotIn(self.SNOW_MARKER, texts)

    def test_does_not_change_tiles_or_on_hold_banner(self):
        # The theme must layer on top of the existing landing screen,
        # not change it: all three tiles, their Select buttons, and
        # the Flight Planning Parsing "on hold" banner must all still
        # be exactly as they are when the theme is inactive.
        at = AppTest.from_file("app.py")
        at.session_state["_test_today"] = self.IN_WINDOW_DATE
        at.run(timeout=30)
        self.assertFalse(at.exception)
        texts = self._markdown_texts(at)
        self.assertIn("Getting It Done", texts)
        self.assertIn("Flight Planning Parsing", texts)
        select_keys = sorted(b.key for b in at.button if b.key and b.key.startswith("select_"))
        self.assertEqual(
            select_keys,
            sorted(["select_Trip Preference Parsing", "select_Flight Planning Parsing", "select_Weekly Report"]),
        )
        disabled_btn = next(b for b in at.button if b.key == "select_Flight Planning Parsing")
        self.assertTrue(disabled_btn.disabled)

    def test_does_not_appear_on_a_task_screen(self):
        at = AppTest.from_file("app.py")
        at.session_state["_test_today"] = self.IN_WINDOW_DATE
        at.run(timeout=30)
        at.button(key="select_Weekly Report").click().run(timeout=30)
        self.assertFalse(at.exception)
        self.assertEqual(at.session_state["task"], "Weekly Report")
        texts = self._markdown_texts(at)
        self.assertNotIn(self.HEADLINE, texts)
        self.assertNotIn(self.SNOW_MARKER, texts)


# ---------------------------------------------------------------------------
# Pure-Python FFT + spectral-peak helpers for HolidayMusicTests' self-check
# below (no numpy -- see tools/generate_jingle_bells.py's own module
# docstring for why). These analyze the *actual rendered audio* coming out
# of tools.generate_jingle_bells's synthesis functions; nothing here reads
# amplitude/frequency values out of that module's source and calls it
# "verified" -- every number asserted on below is measured from a waveform.
# ---------------------------------------------------------------------------
def _next_pow2(n):
    p = 1
    while p < n:
        p <<= 1
    return p


def _fft(a):
    """Iterative radix-2 Cooley-Tukey FFT. len(a) must be a power of 2."""
    n = len(a)
    a = list(a)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            a[i], a[j] = a[j], a[i]
    length = 2
    while length <= n:
        wlen = cmath.exp(-2j * math.pi / length)
        half = length // 2
        for start in range(0, n, length):
            w = 1 + 0j
            for k in range(half):
                u = a[start + k]
                v = a[start + k + half] * w
                a[start + k] = u + v
                a[start + k + half] = u - v
                w *= wlen
        length <<= 1
    return a


def _hann_window(n):
    if n <= 1:
        return [1.0] * n
    return [0.5 - 0.5 * math.cos(2 * math.pi * i / (n - 1)) for i in range(n)]


def _magnitude_spectrum(samples, sample_rate, fft_size):
    """Hann-windowed, zero-padded magnitude spectrum. Zero-padding past
    the real sample count doesn't add information, but it does let
    _refine_peak() below interpolate a peak's true frequency far more
    precisely than the raw bin spacing -- needed here to tell a
    perfectly-in-tune note from one that's a few cents off."""
    n = len(samples)
    windowed = [s * w for s, w in zip(samples, _hann_window(n))]
    padded = windowed + [0.0] * (fft_size - n)
    spectrum = _fft(padded)
    mags = [abs(c) for c in spectrum[: fft_size // 2]]
    freqs = [k * sample_rate / fft_size for k in range(fft_size // 2)]
    return freqs, mags


def _refine_peak(freqs, mags, k):
    """Quadratic interpolation of the log-magnitude spectrum around
    bin k -- standard sub-bin peak-frequency estimation for an
    isolated sinusoid under a Hann window."""
    if k <= 0 or k >= len(mags) - 1 or mags[k] <= 0:
        return freqs[k], mags[k]
    a = math.log(mags[k - 1] + 1e-20)
    b = math.log(mags[k] + 1e-20)
    c = math.log(mags[k + 1] + 1e-20)
    denom = a - 2 * b + c
    p = 0.5 * (a - c) / denom if denom != 0 else 0.0
    bin_width = freqs[1] - freqs[0]
    return freqs[k] + p * bin_width, math.exp(b - 0.25 * (a - c) * p)


def _strongest_peak(freqs, mags, f_lo, f_hi):
    best = None
    for k in range(1, len(mags) - 1):
        if not (f_lo <= freqs[k] <= f_hi):
            continue
        if mags[k] >= mags[k - 1] and mags[k] >= mags[k + 1]:
            if best is None or mags[k] > best[1]:
                best = (k, mags[k])
    if best is None:
        return None
    return _refine_peak(freqs, mags, best[0])


def _peaks_above(freqs, mags, f_lo, f_hi, threshold):
    peaks = []
    for k in range(1, len(mags) - 1):
        if not (f_lo <= freqs[k] <= f_hi):
            continue
        if mags[k] < threshold:
            continue
        if mags[k] >= mags[k - 1] and mags[k] >= mags[k + 1]:
            peaks.append(_refine_peak(freqs, mags, k))
    return peaks


def _cents(f1, f2):
    return 1200.0 * math.log2(f1 / f2)


def _spectral_flatness(samples, sample_rate):
    """Geometric mean / arithmetic mean of the power spectrum -- 1.0 for
    perfectly flat (white-noise-like) spectra, close to 0 for a signal
    dominated by one or a few narrow tonal peaks."""
    fft_size = _next_pow2(len(samples))
    _freqs, mags = _magnitude_spectrum(samples, sample_rate, fft_size)
    power = [m * m + 1e-12 for m in mags[1:]]  # skip the DC bin
    geo_mean = math.exp(sum(math.log(p) for p in power) / len(power))
    arith_mean = sum(power) / len(power)
    return geo_mean / arith_mean


JINGLE_BELLS_ANALYSIS_FFT_SIZE = 16384
JINGLE_BELLS_ANALYSIS_SKIP_SECONDS = 0.01
JINGLE_BELLS_ANALYSIS_WINDOW_SECONDS = 0.08
JINGLE_BELLS_BASS_WINDOW_SECONDS = 0.15


def _extract(buffer, start_seconds, window_seconds, sample_rate):
    start = round(start_seconds * sample_rate)
    length = round(window_seconds * sample_rate)
    return buffer[start:start + length]


@unittest.skipUnless(_APPTEST_AVAILABLE, "streamlit.testing.v1.AppTest not available")
class HolidayMusicTests(unittest.TestCase):
    """The landing screen's "play/pause music" custom component (app.py's
    HOLIDAY_MUSIC_ENABLED, _holiday_music_component_html(), and the
    st.components.v1.html iframe next to the holiday banner).

    AppTest cannot execute the component's own JavaScript (play/pause,
    the autoplay attempt, the first-interaction fallback) -- there is no
    real browser behind it. What IS checked here, directly against the
    rendered srcdoc HTML string AppTest exposes for the iframe element
    (via at.get("iframe")[0].proto.srcdoc), is everything about *what
    got sent to the browser*: the button's two label strings, the
    hidden <audio> tag's attributes (no `controls`, `loop` present, a
    `data:` URI `src`), the complete absence of an `autoplay` attribute
    anywhere, and that the script text itself contains both the
    load-time play() attempt and the first-interaction fallback
    registration. The real, live autoplay/click behavior in an actual
    browser is covered separately by a manual Playwright check (see the
    report for this task), not by this suite.
    """

    IN_WINDOW_DATE = date(2025, 12, 25)
    OUT_OF_WINDOW_DATE = date(2025, 6, 15)
    WAV_PATH = Path(__file__).resolve().parent / "assets" / "jingle_bells_v3.wav"

    @classmethod
    def setUpClass(cls):
        # Rendered once for the whole class: the self-check tests below
        # (lead pitch/harmonic purity, bass chord tones, sleigh-bell
        # noise character) all analyze these same three *separate*,
        # unmixed voice buffers -- not the final mixed-down WAV -- so
        # that, say, a bass pluck's own energy under a melody note
        # can't masquerade as a spurious partial in the lead's own
        # spectrum. Each buffer is still the real output of this
        # project's actual synthesis functions (_synthesize_bell() /
        # _synthesize_bass_pluck() / _synthesize_sleigh_hit()), just
        # captured before they're added together for playback.
        cls.lead, cls.bass, cls.sleigh, cls.total_seconds, cls.events = (
            jingle_bells._render_voices()
        )

    @staticmethod
    def _iframe_srcdoc(at):
        iframes = at.get("iframe")
        return iframes[0].proto.srcdoc if iframes else None

    @staticmethod
    def _audio_tag(srcdoc):
        match = re.search(r"<audio[^>]*>", srcdoc)
        return match.group(0) if match else None

    def test_no_toggle_and_no_native_audio_element(self):
        at = AppTest.from_file("app.py")
        at.session_state["_test_today"] = self.IN_WINDOW_DATE
        at.run(timeout=30)
        self.assertFalse(at.exception)
        self.assertEqual(len(at.toggle), 0)
        self.assertEqual(len(at.get("audio")), 0)

    def test_component_present_with_button_and_hidden_audio_when_active(self):
        at = AppTest.from_file("app.py")
        at.session_state["_test_today"] = self.IN_WINDOW_DATE
        at.run(timeout=30)
        self.assertFalse(at.exception)
        srcdoc = self._iframe_srcdoc(at)
        self.assertIsNotNone(srcdoc, "no iframe component rendered")
        self.assertIn("Play music", srcdoc)
        audio_tag = self._audio_tag(srcdoc)
        self.assertIsNotNone(audio_tag, "no <audio> element in the component HTML")
        self.assertNotIn("controls", audio_tag)
        self.assertIn("loop", audio_tag)
        self.assertIn('src="data:audio/wav;base64,', audio_tag)

    def test_component_absent_when_date_outside_window(self):
        at = AppTest.from_file("app.py")
        at.session_state["_test_today"] = self.OUT_OF_WINDOW_DATE
        at.run(timeout=30)
        self.assertFalse(at.exception)
        self.assertIsNone(self._iframe_srcdoc(at))

    def test_component_absent_when_theme_disabled(self):
        at = AppTest.from_file("app.py")
        at.session_state["_test_holiday_enabled"] = False
        at.session_state["_test_today"] = self.IN_WINDOW_DATE
        at.run(timeout=30)
        self.assertFalse(at.exception)
        self.assertIsNone(self._iframe_srcdoc(at))

    def test_component_absent_when_music_disabled(self):
        at = AppTest.from_file("app.py")
        at.session_state["_test_holiday_music_enabled"] = False
        at.session_state["_test_today"] = self.IN_WINDOW_DATE
        at.run(timeout=30)
        self.assertFalse(at.exception)
        self.assertIsNone(self._iframe_srcdoc(at))
        # The theme's own banner/snow are unaffected by disabling just
        # the music half of the feature.
        texts = " ".join(m.value for m in at.markdown)
        self.assertIn("Happy Holidays", texts)

    def test_no_autoplay_attribute_and_script_has_play_and_fallback(self):
        at = AppTest.from_file("app.py")
        at.session_state["_test_today"] = self.IN_WINDOW_DATE
        at.run(timeout=30)
        self.assertFalse(at.exception)
        srcdoc = self._iframe_srcdoc(at)
        # Precisely the HTML *attribute* -- not a blind substring check
        # of the whole document, which would also match the word
        # "autoplay" inside this script's own explanatory comments.
        for tag in re.findall(r"<[a-zA-Z][^>]*>", srcdoc):
            self.assertNotIn("autoplay", tag, f"autoplay attribute found on {tag!r}")
        self.assertIn("audio.play()", srcdoc)
        self.assertIn("registerFirstInteractionFallback", srcdoc)
        self.assertIn("addEventListener", srcdoc)

    def test_wav_file_is_valid_and_within_spec(self):
        # Check (e): file-level properties, read from the actual file on
        # disk (not from the in-memory voice buffers used elsewhere in
        # this class), since this is specifically about what ships.
        self.assertTrue(self.WAV_PATH.is_file(), f"{self.WAV_PATH} does not exist")
        with wave.open(str(self.WAV_PATH), "rb") as wav_file:
            self.assertEqual(wav_file.getnchannels(), 1, "must be mono")
            self.assertEqual(wav_file.getsampwidth(), 2, "must be 16-bit")
            self.assertEqual(wav_file.getframerate(), 32000, "must be 32000 Hz")
            n_frames = wav_file.getnframes()
            frame_rate = wav_file.getframerate()
            raw = wav_file.readframes(n_frames)
        duration_seconds = n_frames / frame_rate
        self.assertGreaterEqual(duration_seconds, 30)
        self.assertLessEqual(duration_seconds, 45)
        size_bytes = self.WAV_PATH.stat().st_size
        self.assertLess(size_bytes, 3 * 1024 * 1024)

        samples = struct.unpack(f"<{n_frames}h", raw)
        peak = max(abs(s) for s in samples)
        self.assertLessEqual(peak / 32767.0, 0.30 + 1e-6, "peak must be at most 0.30")
        last_second = samples[-frame_rate:]
        self.assertTrue(all(s == 0 for s in last_second), "final second must be silent")

    def test_melody_readback_and_transposition(self):
        # Check (e)'s melody/transposition half: re-read the notes from
        # the generator rather than re-typing the expected melody blind.
        notes = jingle_bells._verify_chorus()
        expected = [
            ("E", "q"), ("E", "q"), ("E", "h"),
            ("E", "q"), ("E", "q"), ("E", "h"),
            ("E", "q"), ("G", "q"), ("C", "dq"), ("D", "e"),
            ("E", "w"),
            ("F", "q"), ("F", "q"), ("F", "dq"), ("F", "e"),
            ("F", "q"), ("E", "q"), ("E", "q"), ("E", "e"), ("E", "e"),
            ("E", "q"), ("D", "q"), ("D", "q"), ("E", "q"),
            ("D", "h"), ("G", "h"),
        ]
        self.assertEqual(len(notes), 26)
        self.assertEqual(notes, expected)

        base_freq = jingle_bells._freq(jingle_bells.LETTER_SEMITONES["E"])
        transposed_freq = jingle_bells._freq(
            jingle_bells.LETTER_SEMITONES["E"] + jingle_bells.WHOLE_STEP_SEMITONES
        )
        ratio = transposed_freq / base_freq
        self.assertAlmostEqual(ratio, 2.0 ** (2.0 / 12.0), places=9)

    def test_lead_notes_are_in_tune_within_10_cents(self):
        # Check (a): for every lead-note onset, the strongest peak in
        # 250-1500 Hz must be within 10 cents of the note's expected
        # frequency. All of this piece's lead frequencies (melody,
        # flourish, chime, in both the C and D passes) fall well inside
        # that range, so a single range covers every note.
        worst_cents = 0.0
        for ev in self.events["lead"]:
            segment = _extract(
                self.lead,
                ev["start_seconds"] + JINGLE_BELLS_ANALYSIS_SKIP_SECONDS,
                JINGLE_BELLS_ANALYSIS_WINDOW_SECONDS,
                jingle_bells.SAMPLE_RATE,
            )
            freqs, mags = _magnitude_spectrum(
                segment, jingle_bells.SAMPLE_RATE, JINGLE_BELLS_ANALYSIS_FFT_SIZE
            )
            peak = _strongest_peak(freqs, mags, 250, 1500)
            self.assertIsNotNone(peak, f"no spectral peak found for {ev}")
            peak_freq, _peak_mag = peak
            cents_error = abs(_cents(peak_freq, ev["freq_hz"]))
            worst_cents = max(worst_cents, cents_error)
            self.assertLessEqual(
                cents_error, 10.0,
                f"{ev['pass_name']} bar={ev['bar_index']} letter={ev['letter']} "
                f"expected {ev['freq_hz']:.2f} Hz, measured {peak_freq:.2f} Hz "
                f"({cents_error:.2f} cents off)",
            )
        self._worst_lead_cents_error = worst_cents

    def test_lead_notes_have_only_harmonic_partials(self):
        # Check (b) -- this is what would have caught v2's inharmonic
        # bell: for every lead note, any spectral peak above 0.1x the
        # fundamental's own amplitude, between 250 and 3000 Hz, must be
        # within 2% of SOME integer multiple of that fundamental.
        spurious_found = []
        for ev in self.events["lead"]:
            segment = _extract(
                self.lead,
                ev["start_seconds"] + JINGLE_BELLS_ANALYSIS_SKIP_SECONDS,
                JINGLE_BELLS_ANALYSIS_WINDOW_SECONDS,
                jingle_bells.SAMPLE_RATE,
            )
            freqs, mags = _magnitude_spectrum(
                segment, jingle_bells.SAMPLE_RATE, JINGLE_BELLS_ANALYSIS_FFT_SIZE
            )
            peak = _strongest_peak(freqs, mags, 250, 1500)
            self.assertIsNotNone(peak, f"no spectral peak found for {ev}")
            peak_freq, peak_mag = peak
            max_n = int(3000 / peak_freq) + 2
            for other_freq, other_mag in _peaks_above(freqs, mags, 250, 3000, 0.1 * peak_mag):
                is_harmonic = any(
                    abs(other_freq - n * peak_freq) / (n * peak_freq) < 0.02
                    for n in range(1, max_n)
                )
                if not is_harmonic:
                    spurious_found.append((ev, other_freq, other_mag / peak_mag))
        self.assertEqual(
            spurious_found, [],
            f"non-harmonic spectral peak(s) found: {spurious_found}",
        )

    def test_bass_follows_the_chord_of_each_bar(self):
        # Check (c): every bass pluck's measured pitch must match its
        # bar's chord (root on beats 1/3, fifth on 2/4), including the
        # D-major pass's +2-semitone shift -- CHORD_PER_BAR plus
        # LETTER_SEMITONES/FIFTH_SEMITONES in tools/generate_jingle_bells.py
        # is the "table above" this checks against, not a separate copy
        # of expected numbers kept here.
        self.assertEqual(len(self.events["bass"]), 8 * 4 * 2)  # 8 bars x 4 beats x 2 passes
        mismatches = []
        for ev in self.events["bass"]:
            segment = _extract(
                self.bass,
                ev["start_seconds"] + JINGLE_BELLS_ANALYSIS_SKIP_SECONDS,
                JINGLE_BELLS_BASS_WINDOW_SECONDS,
                jingle_bells.SAMPLE_RATE,
            )
            freqs, mags = _magnitude_spectrum(
                segment, jingle_bells.SAMPLE_RATE, JINGLE_BELLS_ANALYSIS_FFT_SIZE
            )
            peak = _strongest_peak(freqs, mags, 80, 400)
            if peak is None:
                mismatches.append((ev, None))
                continue
            peak_freq, _peak_mag = peak
            if abs(_cents(peak_freq, ev["freq_hz"])) > 10.0:
                mismatches.append((ev, peak_freq))
        self.assertEqual(mismatches, [], f"bass pitch mismatches: {mismatches}")

    def test_sleigh_bell_intro_is_noise_like_not_tonal(self):
        # Check (d): the 2-bar sleigh-only intro must have no strong
        # narrow tonal peak -- measured as spectral flatness (1.0 =
        # perfectly flat/white, near 0 = dominated by one or a few tones).
        # A real sine tone through the same measurement scores roughly
        # 1e-3 or lower; this threshold sits well above that and well
        # below genuine broadband noise, which is comfortably above 0.3
        # in practice for this filter.
        intro = self.events["intro"][0]
        segment = self.sleigh[
            round(intro["start_seconds"] * jingle_bells.SAMPLE_RATE):
            round(intro["end_seconds"] * jingle_bells.SAMPLE_RATE)
        ]
        flatness = _spectral_flatness(segment, jingle_bells.SAMPLE_RATE)
        self._intro_spectral_flatness = flatness
        self.assertGreater(flatness, 0.15, f"intro sounds tonal, not noise-like (flatness={flatness:.4f})")


if __name__ == "__main__":
    unittest.main(verbosity=2)
