import tempfile
import unittest
from pathlib import Path

from study_core.academic import AUTUMN_2026
from study_core.db import open_store
from study_core.repo_habit import add_manual, list_habits, rebuild_habits, record_inferred, record_rejected
from study_core.repo_mistake import add_mistake, list_mistakes, resolve, stats
from study_core.repo_progress import (
    advance_to,
    clear_chapter_name,
    clear_chapter_progress,
    learned_set,
    list_chapter_names,
    list_chapter_progress,
    max_learned,
    set_chapter_name,
)
from study_core.repo_schedule import (
    add_exception,
    add_preference,
    conflicts,
    delete_schedule,
    insert_schedule,
    list_preferences,
    occurrences,
    update_schedule,
    week_view,
)
from study_core.repo_subject import (
    is_ai_enabled,
    list_subjects,
    register_subject,
    set_ai_subjects,
)
from study_core.repo_term import active_term, import_calendar, is_study_allowed
from study_core.repo_todo import (
    create_todo,
    delete_todo,
    list_todos,
    plan_lines,
    set_done,
    update_todo,
)


class StoreCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = open_store(self.tmp / "learner.db")
        import_calendar(self.store, AUTUMN_2026)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()


class TermTest(StoreCase):
    def test_import_is_idempotent(self):
        first = import_calendar(self.store, AUTUMN_2026)
        second = import_calendar(self.store, AUTUMN_2026)
        self.assertEqual(first, second)
        self.assertEqual(int(self.store.one("SELECT COUNT(*) c FROM term")["c"]), 1)
        self.assertEqual(
            int(self.store.one("SELECT COUNT(*) c FROM term_event")["c"]), len(AUTUMN_2026.events)
        )

    def test_active_term_round_trip(self):
        term = active_term(self.store)
        self.assertEqual(term.name, "2026-2027-1")
        self.assertEqual(term.start_date, "2026-09-21")
        self.assertEqual(term.total_weeks, 18)
        # 两个调休日从 teaching_day 重建为 overrides
        self.assertEqual(len(term.overrides), 2)
        self.assertEqual({o.date for o in term.overrides}, {"2026-09-20", "2026-10-10"})

    def test_study_allowed(self):
        self.assertTrue(is_study_allowed(self.store, "2026-12-01"))
        self.assertFalse(is_study_allowed(self.store, "2027-02-01"))


class SubjectTest(StoreCase):
    def test_register_and_ai_flag(self):
        register_subject(self.store, "phy", "大学物理(B)II")
        self.assertEqual([s.course_code for s in list_subjects(self.store)], ["PHY"])
        set_ai_subjects(self.store, ["phy"])
        self.assertTrue(is_ai_enabled(self.store, "PHY"))
        with self.assertRaises(ValueError):
            set_ai_subjects(self.store, ["NOPE"])


class ScheduleRepoTest(StoreCase):
    def add_class(self, **over):
        values = dict(
            title="大学物理(B)II",
            start_time="14:00",
            end_time="15:40",
            weekday=3,
            recurring=True,
            week_start=1,
            week_end=1,
            course_code="PHY",
        )
        values.update(over)
        return insert_schedule(self.store, **values)

    def test_insert_and_week_view(self):
        row = self.add_class()
        self.assertEqual(row.weekday, 3)
        view = week_view(self.store, "2026-09-21", "2026-09-27")
        day = [d for d in view["days"] if d["date"] == "2026-09-23"][0]
        self.assertEqual([o.title for o in day["occurrences"]], ["大学物理(B)II"])
        self.assertTrue(any(s.start == "15:40" for s in day["free"]))

    def test_validation_message(self):
        with self.assertRaises(ValueError) as ctx:
            insert_schedule(
                self.store, title="x", start_time="25:00", end_time="26:00", date="2026-09-23"
            )
        self.assertIn("开始时间要写成 HH:MM", str(ctx.exception))

    def test_conflict_detected(self):
        self.add_class()
        self.add_class(id=None, title="晚课", start_time="15:00", end_time="16:00")
        found = conflicts(self.store, "2026-09-21", "2026-09-27")
        self.assertEqual(len(found), 1)
        self.assertIn("重叠 40 分钟", found[0].detail)

    def test_update_and_delete(self):
        row = self.add_class()
        updated = update_schedule(self.store, row.id, title="大学物理(B)II · 改")
        self.assertEqual(updated.title, "大学物理(B)II · 改")
        self.assertTrue(delete_schedule(self.store, row.id))
        self.assertEqual(occurrences(self.store, "2026-09-21", "2026-09-27"), [])

    def test_exception_reschedule(self):
        row = self.add_class()
        add_exception(
            self.store,
            date="2026-09-23",
            kind="reschedule",
            schedule_id=row.id,
            new_date="2026-09-24",
            new_start="10:00",
            new_end="11:00",
        )
        occs = occurrences(self.store, "2026-09-21", "2026-09-27")
        self.assertEqual([(o.date, o.start) for o in occs], [("2026-09-24", "10:00")])
        self.assertTrue(occs[0].from_exception)

    def test_preferences(self):
        add_preference(
            self.store,
            weekday_from=3,
            weekday_to=3,
            mode="avoid",
            start_time="19:00",
            end_time="22:00",
            reason="晚上不想学",
        )
        prefs = list_preferences(self.store)
        self.assertEqual(len(prefs), 1)
        self.assertEqual(prefs[0].reason, "晚上不想学")


class TodoRepoTest(StoreCase):
    def test_create_and_list(self):
        t = create_todo(self.store, title="实验报告", due_date="2026-09-25", est_minutes=90)
        self.assertEqual(t.est_minutes, 90)
        self.assertEqual([x.id for x in list_todos(self.store)], [t.id])
        set_done(self.store, t.id)
        self.assertEqual(list_todos(self.store), [])
        self.assertEqual(len(list_todos(self.store, include_done=True)), 1)

    def test_validation(self):
        with self.assertRaises(ValueError):
            create_todo(self.store, title="", due_date="2026-09-25", est_minutes=30)
        with self.assertRaises(ValueError):
            create_todo(self.store, title="x", due_date="2026-02-30", est_minutes=30)
        with self.assertRaises(ValueError):
            create_todo(self.store, title="x", due_date="2026-09-25", est_minutes=3)
        t = create_todo(self.store, title="x", due_date="2026-09-25", est_minutes=30)
        with self.assertRaises(ValueError):
            update_todo(self.store, t.id, prefer_window="24:00-25:00")

    def test_update_and_delete(self):
        t = create_todo(self.store, title="x", due_date="2026-09-25", est_minutes=30)
        u = update_todo(self.store, t.id, title="y", est_minutes=45)
        self.assertEqual((u.title, u.est_minutes), ("y", 45))
        self.assertTrue(delete_todo(self.store, t.id))

    def test_plan_lines(self):
        t = create_todo(
            self.store,
            title="背单词",
            due_date="2026-09-20",
            est_minutes=30,
            prefer_window="morning",
            detail="第 3 单元",
        )
        out = plan_lines(self.store, "2026-09-25")
        line = out["lines"][0]
        self.assertIn(f"[#{t.id}]", line)
        self.assertIn("已过期", line)
        self.assertIn("期望时段 上午 06:00-12:00", line)
        self.assertEqual(out["total"], 1)


class ProgressRepoTest(StoreCase):
    def test_advance_and_clear(self):
        register_subject(self.store, "phy", "大学物理")
        advance_to(self.store, "PHY", 3)
        self.assertEqual(learned_set(self.store, "phy"), {1, 2, 3})
        self.assertEqual(max_learned(self.store, "PHY"), 3)
        rows = list_chapter_progress(self.store, "PHY")
        self.assertEqual([r["status"] for r in rows], ["done", "done", "learning"])
        self.assertEqual(clear_chapter_progress(self.store, "PHY"), 3)
        self.assertEqual(learned_set(self.store, "PHY"), set())

    def test_chapter_names(self):
        register_subject(self.store, "PHY", "大学物理")
        set_chapter_name(self.store, "PHY", 2, "静电场")
        self.assertEqual(list_chapter_names(self.store, "PHY"), {2: "静电场"})
        self.assertTrue(clear_chapter_name(self.store, "PHY", 2))

    def test_subject_db_file_is_separate(self):
        register_subject(self.store, "PHY", "大学物理")
        advance_to(self.store, "PHY", 1)
        self.assertTrue((self.tmp / "learners" / "learner-phy.db").exists())


class HabitRepoTest(StoreCase):
    def test_inferred_rebuild_and_dedupe(self):
        record_inferred(
            self.store,
            [
                {"dimension": "study_time", "key": "21-24", "value": "晚上学", "snippet": "a"},
                {"dimension": "study_time", "key": "21-24", "value": "晚上学", "snippet": "b"},
            ],
            course="PHY",
            source_type="message",
            source_id=7,
        )
        report = rebuild_habits(self.store, "PHY")
        self.assertEqual(report, {"habits": 1, "evidence": 1})
        rows = list_habits(self.store, course="PHY")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["evidence_count"], 1)
        self.assertEqual(rows[0]["confidence"], 0.6)

    def test_rebuild_is_idempotent(self):
        record_inferred(
            self.store,
            [{"dimension": "attention", "key": "单次", "value": "45 分钟"}],
            course="PHY",
            source_type="event",
            source_id=1,
        )
        first = rebuild_habits(self.store, "PHY")
        second = rebuild_habits(self.store, "PHY")
        self.assertEqual(first, second)
        self.assertEqual(len(list_habits(self.store, course="PHY")), 1)

    def test_rejected_status(self):
        record_inferred(
            self.store,
            [{"dimension": "study_time", "key": "早上", "value": "背单词"}],
            course="PHY",
            source_type="message",
            source_id=1,
        )
        rebuild_habits(self.store, "PHY")
        record_rejected(self.store, dimension="study_time", key="早上", course="PHY")
        rebuild_habits(self.store, "PHY")
        rows = list_habits(self.store, course="PHY")
        self.assertEqual(rows, [])  # rejected 不算 active
        allrows = list_habits(self.store, course="PHY", active_only=False)
        self.assertEqual(allrows[0]["status"], "rejected")

    def test_manual_wins_over_model(self):
        add_manual(self.store, dimension="study_time", key="21-24", value="中文详细网课")
        record_inferred(
            self.store,
            [{"dimension": "study_time", "key": "21-24", "value": "CS 英文网课"}],
            course=None,
            source_type="message",
            source_id=1,
        )
        rebuild_habits(self.store)
        rows = list_habits(self.store)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "manual")
        self.assertEqual(rows[0]["value"], "中文详细网课")

    def test_cross_course_isolation(self):
        register_subject(self.store, "PHY", "大学物理")
        register_subject(self.store, "CHN", "大学化学")
        record_inferred(
            self.store,
            [{"dimension": "learn_method", "key": "网课", "value": "中文详细网课"}],
            course="PHY",
            source_type="message",
            source_id=1,
        )
        rebuild_habits(self.store, "PHY")
        self.assertEqual(len(list_habits(self.store, course="PHY")), 1)
        self.assertEqual(len(list_habits(self.store, course="CHN")), 0)
        self.assertTrue((self.tmp / "learners" / "learner-phy.db").exists())


class MistakeRepoTest(StoreCase):
    def test_crud_and_stats(self):
        m = add_mistake(self.store, course_code="PHY", title="薄膜干涉", error_type="concept")
        self.assertEqual(stats(self.store)["total"], 1)
        self.assertEqual(stats(self.store)["unresolved"], 1)
        self.assertTrue(resolve(self.store, m.id))
        self.assertEqual(stats(self.store)["unresolved"], 0)
        self.assertEqual(len(list_mistakes(self.store, include_resolved=False)), 0)


if __name__ == "__main__":
    unittest.main()
