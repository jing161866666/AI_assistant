import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from study_core.academic import AUTUMN_2026
from study_core.api import create_app
from study_core.db import open_store
from study_core.repo_subject import register_subject
from study_core.repo_term import import_calendar


class ApiTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = open_store(self.tmp / "learner.db")
        import_calendar(self.store, AUTUMN_2026)
        register_subject(self.store, "PHY", "大学物理(B)II", ai_enabled=True)
        self.app = create_app(self.store)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_health(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertGreater(body["tables"], 10)

    def test_index_page_has_no_external_assets(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Python 版接口", r.text)
        self.assertNotIn("<script", r.text)

    def test_todo_flow(self):
        r = self.client.post(
            "/api/todos",
            json={"title": "实验报告", "due_date": "2026-09-25", "est_minutes": 90},
        )
        self.assertEqual(r.status_code, 201, r.text)
        tid = r.json()["id"]

        rows = self.client.get("/api/todos").json()
        self.assertEqual([x["title"] for x in rows], ["实验报告"])

        r = self.client.post(f"/api/todos/{tid}/done")
        self.assertTrue(r.json()["done"])
        self.assertEqual(self.client.get("/api/todos").json(), [])

        bad = self.client.post(
            "/api/todos", json={"title": "", "due_date": "2026-09-25", "est_minutes": 30}
        )
        self.assertEqual(bad.status_code, 400)

    def test_schedule_and_week(self):
        r = self.client.post(
            "/api/schedules",
            json={
                "title": "大学物理(B)II",
                "start_time": "14:00",
                "end_time": "15:40",
                "weekday": 3,
                "recurring": True,
                "week_start": 1,
                "week_end": 16,
                "course_code": "PHY",
            },
        )
        self.assertEqual(r.status_code, 201, r.text)

        week = self.client.get("/api/week", params={"start": "2026-09-21", "end": "2026-09-27"}).json()
        self.assertEqual(week["week"], 1)
        wed = [d for d in week["days"] if d["date"] == "2026-09-23"][0]
        self.assertEqual([o["title"] for o in wed["occurrences"]], ["大学物理(B)II"])
        self.assertTrue(wed["free"])

        bad = self.client.post(
            "/api/schedules", json={"title": "x", "start_time": "25:00", "end_time": "26:00"}
        )
        self.assertEqual(bad.status_code, 400)

    def test_subjects_and_habits(self):
        self.assertEqual(self.client.get("/api/subjects").json()[0]["code"], "PHY")
        r = self.client.post("/api/subjects/ai", json=["PHY"])
        self.assertEqual(r.json()["enabled"], ["PHY"])

        r = self.client.post(
            "/api/habits/manual",
            json={"dimension": "study_time", "key": "21-24", "value": "中文详细网课", "course": "PHY"},
        )
        self.assertEqual(r.status_code, 201, r.text)
        habits = self.client.get("/api/habits", params={"course": "PHY"}).json()
        self.assertEqual(habits[0]["value"], "中文详细网课")

    def test_plan(self):
        self.client.post(
            "/api/schedules",
            json={
                "title": "大学物理(B)II",
                "start_time": "14:00",
                "end_time": "15:40",
                "weekday": 3,
                "recurring": True,
                "week_start": 1,
                "week_end": 16,
                "course_code": "PHY",
            },
        )
        r = self.client.post(
            "/api/plan",
            json={
                "start": "2026-09-23",
                "end": "2026-09-23",
                # 上课 100 分钟也计入学习时长，per_day 给够才能排出预习/复习
                "per_day_minutes": 300,
                "courses": ["PHY"],
                "weights": {"PHY": 1.0},
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        blocks = r.json()["blocks"]
        self.assertTrue(blocks)
        kinds = {b["kind"] for b in blocks}
        self.assertIn("preview", kinds)
        self.assertIn("review", kinds)
        # 预习只能在 14:00 前，复习只能在 15:40 后
        for b in blocks:
            if b["kind"] == "preview":
                self.assertLessEqual(b["end"], "14:00")
            if b["kind"] == "review":
                self.assertGreaterEqual(b["start"], "15:40")

    def test_search_needs_textbook_dir(self):
        r = self.client.get("/api/search", params={"file": "course-phy.db", "q": "干涉"})
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
