import tempfile
import unittest
from pathlib import Path

from study_core.academic import AUTUMN_2026
from study_core.db import open_store
from study_core.migrate import migrate_all, migrate_subject_memory
from study_core.repo_subject import register_subject
from study_core.repo_term import import_calendar


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = open_store(self.tmp / "learner.db")
        import_calendar(self.store, AUTUMN_2026)
        register_subject(self.store, "PHY", "大学物理")

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def seed_shared(self):
        hid = self.store.x(
            """INSERT INTO habit
                 (dimension, key, value, course_code, confidence, evidence_count, status, source)
               VALUES ('study_time','21-24','中文详细网课','PHY',0.6,2,'active','model')"""
        )
        self.store.x(
            "INSERT INTO habit_evidence (habit_id, source_type, source_id, snippet) VALUES (?,?,?,?)",
            (hid, "message", 3, "用户说晚上看网课"),
        )
        self.store.x(
            """INSERT INTO chapter_progress
                 (course_code, chapter_no, chapter_title, status, confidence, source)
               VALUES ('PHY', 11, '光的干涉', 'learning', 0.8, 'manual')"""
        )
        return hid

    def test_migrate_moves_rows_and_marks(self):
        self.seed_shared()
        r = migrate_subject_memory(self.store, "phy")
        self.assertTrue(r["migrated"])
        self.assertEqual((r["habits"], r["evidence"], r["chapters"]), (1, 1, 1))

        # 共享库不再有旧行
        self.assertEqual(self.store.q("SELECT * FROM habit WHERE course_code = 'PHY'"), [])
        self.assertEqual(self.store.q("SELECT * FROM chapter_progress WHERE course_code = 'PHY'"), [])

        sconn = self.store.subject_db("PHY")
        self.assertEqual(sconn.execute("SELECT COUNT(*) c FROM habit").fetchone()["c"], 1)
        self.assertEqual(sconn.execute("SELECT COUNT(*) c FROM habit_evidence").fetchone()["c"], 1)
        self.assertEqual(sconn.execute("SELECT COUNT(*) c FROM chapter_progress").fetchone()["c"], 1)

    def test_idempotent(self):
        self.seed_shared()
        migrate_subject_memory(self.store, "PHY")
        again = migrate_subject_memory(self.store, "PHY")
        self.assertFalse(again["migrated"])

    def test_migrate_all(self):
        self.seed_shared()
        out = migrate_all(self.store)
        self.assertEqual(out["subjects"], 1)
        self.assertEqual(out["skipped"], [])
        self.assertEqual(out["habits"], 1)


if __name__ == "__main__":
    unittest.main()
