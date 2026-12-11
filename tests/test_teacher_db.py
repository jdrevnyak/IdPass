"""Local storage for shared teacher cards and classroom login events."""

import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "main"))

from online_first_db import OnlineFirstDatabase
from student_db import StudentDatabase


def offline_db(path, classroom_id="214"):
    db = OnlineFirstDatabase.__new__(OnlineFirstDatabase)
    db.mode = "offline"
    db.is_online = False
    db.firebase_db = None
    db.local_db = StudentDatabase(path, classroom_id=classroom_id)
    db.classroom_id = classroom_id
    db.classroom_label = ""
    db.teacher_name = ""
    db.classroom_context = {"classroom_id": classroom_id}
    db._teacher_cards_cache = {}
    db._logged_in_teacher_cache = None
    db._logged_in_teacher_cache_lock = threading.Lock()
    db._cache = {}
    db._throttle = {}
    return db


class TeacherDbTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "students.db")
        self.db = offline_db(self.db_path)

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_enroll_and_recognize_teacher_card(self):
        self.assertTrue(self.db.enroll_teacher_card("aabb", "Alvarez"))
        self.assertTrue(self.db.is_teacher_card("AABB"))
        self.assertEqual(self.db.get_teacher_card_name("aabb"), "Alvarez")

    def test_login_logout_and_period_record(self):
        self.db.enroll_teacher_card("ccdd", "Chen")
        ok, _ = self.db.teacher_login("ccdd", "Chen", at=datetime(2026, 3, 1, 8, 10))
        self.assertTrue(ok)
        logged_in = self.db.get_logged_in_teacher(as_of=datetime(2026, 3, 1, 8, 20))
        self.assertEqual(logged_in["teacher_name"], "Chen")

        row = self.db.save_period_record_for_window(
            2,
            datetime(2026, 3, 1, 8, 12),
            datetime(2026, 3, 1, 8, 55),
        )
        self.assertFalse(row["unclaimed"])
        self.assertEqual(row["teacher_name"], "Chen")

        ok, _ = self.db.teacher_logout(at=datetime(2026, 3, 1, 8, 30))
        self.assertTrue(ok)
        self.assertIsNone(self.db.get_logged_in_teacher(as_of=datetime(2026, 3, 1, 8, 40)))

    def test_migrate_keeps_existing_name(self):
        self.db.enroll_teacher_card("AABB", "Alvarez")
        cards = self.db.migrate_device_teacher_card("AABB", "Other")
        self.assertEqual(cards["AABB"], "Alvarez")


if __name__ == "__main__":
    unittest.main()
