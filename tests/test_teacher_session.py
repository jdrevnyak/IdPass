"""Clock and login/logout rules for classroom teachers."""

import os
import sys
import unittest
from datetime import datetime, date, time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "main"))

from teacher_session import (
    UNCLAIMED,
    classify_clock,
    finished_period,
    last_teacher_during_period,
    logged_in_teacher,
    migrate_device_teacher_card,
    period_record,
    school_day_open,
    should_reset_for_new_day,
    student_outing_allowed,
    teacher_menu_allowed,
)

SCHEDULE = [
    (1, time(7, 25), time(8, 8)),
    (2, time(8, 12), time(8, 55)),
    ("HR", time(8, 55), time(9, 1)),
    (3, time(9, 5), time(9, 48)),
]


def at(h, m, s=0, day=1):
    return datetime(2026, 3, day, h, m, s)


def login(uid, name, when, event_id=""):
    return {
        "id": event_id or f"in-{uid}-{when.isoformat()}",
        "action": "login",
        "teacher_uid": uid,
        "teacher_name": name,
        "at": when,
    }


def logout(when, uid="", name="", event_id=""):
    return {
        "id": event_id or f"out-{when.isoformat()}",
        "action": "logout",
        "teacher_uid": uid,
        "teacher_name": name,
        "at": when,
    }


class SchoolDayWindowTest(unittest.TestCase):
    def test_before_first_bell_is_quiet(self):
        now = at(7, 20)
        self.assertEqual(classify_clock(now, SCHEDULE), "Before School")
        self.assertFalse(school_day_open(now, SCHEDULE))
        self.assertFalse(teacher_menu_allowed(now, SCHEDULE))
        self.assertFalse(student_outing_allowed(now, SCHEDULE))

    def test_during_period_menu_and_outing_ok(self):
        now = at(7, 40)
        self.assertEqual(classify_clock(now, SCHEDULE), "Period 1")
        self.assertTrue(school_day_open(now, SCHEDULE))
        self.assertTrue(teacher_menu_allowed(now, SCHEDULE))
        self.assertTrue(student_outing_allowed(now, SCHEDULE))

    def test_passing_allows_menu_refuses_outing(self):
        now = at(8, 10)
        self.assertEqual(classify_clock(now, SCHEDULE), "Passing")
        self.assertTrue(school_day_open(now, SCHEDULE))
        self.assertTrue(teacher_menu_allowed(now, SCHEDULE))
        self.assertFalse(student_outing_allowed(now, SCHEDULE))

    def test_after_last_period_is_quiet(self):
        # Period 3 ends 9:48 in this truncated schedule.
        now = at(9, 48)
        self.assertEqual(classify_clock(now, SCHEDULE), "After School")
        self.assertFalse(school_day_open(now, SCHEDULE))
        self.assertFalse(teacher_menu_allowed(now, SCHEDULE))
        self.assertFalse(student_outing_allowed(now, SCHEDULE))


class LoggedInTeacherTest(unittest.TestCase):
    def test_later_event_wins(self):
        events = [
            login("a", "Alvarez", at(7, 30)),
            login("c", "Chen", at(8, 15)),
            logout(at(8, 40)),
            login("a", "Alvarez", at(9, 10)),
        ]
        self.assertEqual(
            logged_in_teacher(events, as_of=at(9, 20)),
            {"teacher_uid": "a", "teacher_name": "Alvarez"},
        )
        self.assertIsNone(logged_in_teacher(events, as_of=at(8, 45)))

    def test_new_day_starts_logged_out(self):
        events = [login("a", "Alvarez", at(14, 0, day=1))]
        self.assertIsNone(
            logged_in_teacher(events, as_of=at(7, 40, day=2), school_day=date(2026, 3, 2))
        )
        self.assertTrue(should_reset_for_new_day(date(2026, 3, 1), date(2026, 3, 2)))


class PeriodRecordTest(unittest.TestCase):
    def test_login_during_passing_does_not_rewrite_ended_period(self):
        # Period 1 is 7:25–8:08. Login at 8:10 is after it ended.
        events = [login("c", "Chen", at(8, 10))]
        teacher = last_teacher_during_period(events, at(7, 25), at(8, 8))
        self.assertIsNone(teacher)
        row = period_record(
            events,
            classroom_id="214",
            period_name=1,
            period_start=at(7, 25),
            period_end=at(8, 8),
        )
        self.assertTrue(row["unclaimed"])
        self.assertEqual(row["teacher_name"], UNCLAIMED)

    def test_logout_just_before_bell_still_counts(self):
        events = [
            login("c", "Chen", at(8, 12)),
            logout(at(8, 54)),
        ]
        teacher = last_teacher_during_period(events, at(8, 12), at(8, 55))
        self.assertEqual(teacher, {"teacher_uid": "c", "teacher_name": "Chen"})

    def test_carried_over_login_counts_for_next_period(self):
        # Login during the gap before period 2, still logged in after 8:12.
        events = [login("c", "Chen", at(8, 10))]
        teacher = last_teacher_during_period(events, at(8, 12), at(8, 55))
        self.assertEqual(teacher, {"teacher_uid": "c", "teacher_name": "Chen"})

    def test_empty_period_is_unclaimed(self):
        row = period_record(
            [],
            classroom_id="214",
            period_name="HR",
            period_start=at(8, 55),
            period_end=at(9, 1),
        )
        self.assertTrue(row["unclaimed"])
        self.assertEqual(row["period"], "HR")

    def test_finished_period_detects_leaving_a_period(self):
        finished = finished_period("Period 1", "Passing", at(8, 9), SCHEDULE)
        self.assertIsNotNone(finished)
        name, start, end = finished
        self.assertEqual(name, 1)
        self.assertEqual(start, at(7, 25))
        self.assertEqual(end, at(8, 8))


class MigrateDeviceCardTest(unittest.TestCase):
    def test_copies_device_card_once(self):
        shared = migrate_device_teacher_card(
            {},
            teacher_card_uid="AABB",
            teacher_name="Alvarez",
        )
        self.assertEqual(shared, {"AABB": "Alvarez"})
        again = migrate_device_teacher_card(
            shared,
            teacher_card_uid="AABB",
            teacher_name="Other",
        )
        self.assertEqual(again["AABB"], "Alvarez")


if __name__ == "__main__":
    unittest.main()
