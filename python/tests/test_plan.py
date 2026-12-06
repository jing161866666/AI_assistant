import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from study_core.academic import AUTUMN_2026
from study_core.db import open_store
from study_core.llm import LlmClient
from study_core.repo_schedule import insert_schedule, list_schedules
from study_core.repo_todo import create_todo
from study_core.repo_term import import_calendar
from study_core.webapi import create_web_app


class PlanTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = open_store(self.tmp / "learner.db")
        import_calendar(self.store, AUTUMN_2026)
        self.reply = json.dumps(
            {
                "plan": [
                    {
                        "date": "2026-09-23",
                        "start": "08:00",
                        "end": "09:00",
                        "course_code": "PHY",
                        "kind": "practice",
                        "todo_id": 1,
                        "task": "第 2 章 习题 1-5",
                        "reason": "早八空档",
                    }
                ]
            }
        )

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def client(self, reply: str | None = None):
        app = create_web_app(
            self.store,
            textbook_dir=self.tmp / "textbook",
            client=LlmClient(transport=lambda *a, **k: reply or self.reply),
        )
        return TestClient(app)

    def test_rule_plan(self):
        c = self.client()
        body = c.post("/api/plan", json={"week": 1, "mode": "rule", "perDayMinutes": 120}).json()
        self.assertEqual(body["source"], "rule")
        self.assertIn("blocks", body)
        self.assertEqual(body["perDayMinutes"], 120)

    def test_llm_plan_with_todo(self):
        create_todo(
            self.store,
            title="物理作业",
            due_date="2026-09-25",
            est_minutes=60,
            course_code="PHY",
        )
        c = self.client()
        body = c.post("/api/plan", json={"week": 1, "mode": "llm", "perDayMinutes": 120}).json()
        self.assertEqual(body["source"], "llm", body.get("hint"))
        # 模型块在前；模型没排满时代码会补齐，所以数量可能多于 1
        self.assertGreaterEqual(len(body["blocks"]), 1)
        self.assertEqual(body["blocks"][0]["todo_id"], 1)
        self.assertEqual(body["todoCount"], 1)
        self.assertEqual(body["model"], "fake-extract")

    def test_llm_invalid_block_is_dropped(self):
        create_todo(
            self.store,
            title="物理作业",
            due_date="2026-09-25",
            est_minutes=60,
            course_code="PHY",
        )
        reply = json.dumps(
            {
                "plan": [
                    {
                        "date": "2026-09-23",
                        "start": "03:00",
                        "end": "04:00",
                        "course_code": "PHY",
                        "kind": "practice",
                        "task": "x",
                    }
                ]
            }
        )
        c = self.client(reply)
        body = c.post("/api/plan", json={"week": 1, "mode": "llm"}).json()
        self.assertEqual(body["source"], "failed")
        self.assertEqual(body["blocks"], [])
        self.assertTrue(body["dropped"])
        self.assertTrue(body["hint"])

    def test_llm_network_error_sets_network_hint(self):
        create_todo(
            self.store,
            title="物理作业",
            due_date="2026-09-25",
            est_minutes=60,
            course_code="PHY",
        )

        def boom(*args, **kwargs):
            raise TimeoutError("Request timed out.")

        app = create_web_app(
            self.store, textbook_dir=self.tmp / "textbook", client=LlmClient(transport=boom)
        )
        body = TestClient(app).post("/api/plan", json={"week": 1, "mode": "llm"}).json()
        self.assertIn("模型接口连不上", body["hint"] or "")
        self.assertIn(body["source"], ("rule", "failed"))

    def test_llm_falls_back_to_rule(self):
        from study_core.repo_habit import add_manual
        from study_core.repo_subject import register_subject

        register_subject(self.store, "PHY", "大学物理")
        add_manual(self.store, dimension="investment", key="PHY", value="0.8", course="PHY")

        def boom(*args, **kwargs):
            raise TimeoutError("Request timed out.")

        app = create_web_app(
            self.store, textbook_dir=self.tmp / "textbook", client=LlmClient(transport=boom)
        )
        body = TestClient(app).post("/api/plan", json={"week": 1, "mode": "llm"}).json()
        self.assertEqual(body["source"], "rule")
        self.assertGreater(len(body["blocks"]), 0)
        self.assertIn("已自动改用规则版", body["hint"])

    def test_llm_bad_json_falls_back(self):
        from study_core.repo_habit import add_manual
        from study_core.repo_subject import register_subject

        register_subject(self.store, "PHY", "大学物理")
        add_manual(self.store, dimension="investment", key="PHY", value="0.8", course="PHY")
        c = self.client('{"plan":[]}')
        body = c.post("/api/plan", json={"week": 1, "mode": "llm"}).json()
        self.assertEqual(body["source"], "rule")
        self.assertGreater(len(body["blocks"]), 0)
        self.assertIn("已自动改用规则版", body["hint"])

    def test_apply_plan_skips_overlap(self):
        c = self.client()
        blocks = [{"date": "2026-09-23", "start": "08:00", "end": "09:00", "title": "学习计划"}]
        first = c.post("/api/plan/apply", json={"blocks": blocks}).json()
        self.assertEqual(first["written"], 1)
        second = c.post("/api/plan/apply", json={"blocks": blocks}).json()
        self.assertEqual(second["written"], 0)
        self.assertEqual(second["skipped"][0]["reason"], "与已有安排重叠")
        self.assertIn("跳过 1 块", second["message"])
        # 用 label 兜底标题
        third = c.post(
            "/api/plan/apply",
            json={"blocks": [{"date": "2026-09-24", "start": "08:00", "end": "09:00", "label": "做题"}]},
        ).json()
        self.assertEqual(third["written"], 1)
        titles = [r.title for r in list_schedules(self.store)]
        self.assertIn("做题", titles)

    def test_occupiable_list_and_clear(self):
        insert_schedule(
            self.store,
            title="可占用自习",
            category="life",
            type="other",
            start_time="18:00",
            end_time="19:00",
            weekday=3,
            recurring=True,
            week_start=1,
            week_end=16,
            flexibility=2,
        )
        insert_schedule(
            self.store,
            title="正课",
            category="academic",
            type="course",
            start_time="08:00",
            end_time="09:00",
            weekday=1,
            recurring=True,
            week_start=1,
            week_end=16,
            flexibility=0,
        )
        c = self.client()
        body = c.get("/api/schedule/occupiable").json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["rows"][0]["title"], "可占用自习")
        self.assertIn("每周三", body["rows"][0]["when"])

        cleared = c.delete("/api/schedule/occupiable").json()
        self.assertEqual(cleared["deleted"], 1)
        self.assertEqual(c.get("/api/schedule/occupiable").json()["count"], 0)
        # 正课没被删
        self.assertEqual([r.title for r in list_schedules(self.store)], ["正课"])
        again = c.delete("/api/schedule/occupiable").json()
        self.assertEqual(again["deleted"], 0)


if __name__ == "__main__":
    unittest.main()
