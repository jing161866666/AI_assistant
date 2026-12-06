import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from study_core.academic import AUTUMN_2026
from study_core.db import open_store
from study_core.repo_subject import register_subject
from study_core.repo_term import import_calendar
from study_core.webapi import create_web_app


class WebApiTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = open_store(self.tmp / "learner.db")
        import_calendar(self.store, AUTUMN_2026)
        register_subject(self.store, "PHY", "大学物理(B)II", ai_enabled=True)
        self.client = TestClient(create_web_app(self.store, textbook_dir=None))

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_week_shape(self):
        r = self.client.get("/api/week")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["term"]["total_weeks"], 18)
        self.assertEqual(len(body["days"]), 7)
        self.assertEqual(body["days"][0]["weekday"], "一")  # 前端渲染「周一」
        self.assertIn("context", body)
        self.assertIn("preferences", body["context"])

    def test_courses_and_setup(self):
        body = self.client.get("/api/courses").json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["courses"][0]["code"], "PHY")
        self.assertIn("subjects", body)
        setup = self.client.get("/api/setup/status").json()
        self.assertIn("needsSetup", setup)
        self.assertIn("textbookDbs", setup)

    def test_schedule_crud_roundtrip(self):
        r = self.client.post(
            "/api/schedule",
            json={
                "title": "大学物理(B)II",
                "category": "academic",
                "start_time": "14:00",
                "end_time": "15:40",
                "recurring": 1,
                "weekday": 3,
                "week_start": 1,
                "week_end": 16,
                "flexibility": 0,
            },
        )
        self.assertEqual(r.status_code, 200, r.text)
        sid = r.json()["id"]
        self.assertIn("conflicts", r.json())

        week = self.client.get("/api/week", params={"week": 1}).json()
        wed = [d for d in week["days"] if d["date"] == "2026-09-23"][0]
        self.assertEqual(wed["blocks"][0]["title"], "大学物理(B)II")
        self.assertEqual(wed["blocks"][0]["id"], sid)

        up = self.client.put(f"/api/schedule/{sid}", json={"title": "物理（改）"})
        self.assertTrue(up.json()["ok"])
        self.assertEqual(self.client.get("/api/week", params={"week": 1}).json()["days"][2]["weekday"], "三")

        self.assertTrue(self.client.delete(f"/api/schedule/{sid}").json()["ok"])
        wed = [d for d in self.client.get("/api/week", params={"week": 1}).json()["days"] if d["date"] == "2026-09-23"][0]
        self.assertEqual(wed["blocks"], [])

    def test_todos_stats_and_crud(self):
        r = self.client.post(
            "/api/todos",
            json={"title": "实验报告", "dueDate": "2026-09-25", "estMinutes": 90},
        )
        self.assertEqual(r.status_code, 200, r.text)
        tid = r.json()["todo"]["id"]
        body = self.client.get("/api/todos").json()
        self.assertEqual(body["stats"]["unfinished"], 1)
        self.assertEqual(body["todos"][0]["title"], "实验报告")

        self.client.post(f"/api/todos/{tid}/done", json={"done": True})
        self.assertEqual(self.client.get("/api/todos").json()["stats"]["done"], 1)

        bad = self.client.post("/api/todos", json={"title": "", "dueDate": "2026-09-25", "estMinutes": 30})
        self.assertEqual(bad.status_code, 400)

    def test_study_limits(self):
        body = self.client.get("/api/study-limits").json()
        self.assertEqual(set(body) >= {"ok", "maxBlockMinutes", "maxBreakMinutes"}, True)
        updated = self.client.put("/api/study-limits", json={"maxBlockMinutes": 45}).json()
        self.assertEqual(updated["maxBlockMinutes"], 45)

    def test_preferences(self):
        r = self.client.post(
            "/api/preferences",
            json={"weekdayFrom": 1, "weekdayTo": 5, "start": "12:00", "end": "13:30", "reason": "午休"},
        )
        self.assertTrue(r.json()["ok"])
        self.assertEqual(len(self.client.get("/api/preferences").json()["preferences"]), 1)

    def test_progress_and_chapters(self):
        body = self.client.get("/api/progress", params={"course": "PHY"}).json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["learned"], [])
        chapters = self.client.get("/api/progress/chapters", params={"course": "PHY"}).json()
        self.assertIsInstance(chapters["chapters"], list)

    def test_habits_manual(self):
        r = self.client.post(
            "/api/habits/manual",
            json={"dimension": "study_time", "key": "21-24", "value": "中文详细网课", "course": "PHY"},
        )
        self.assertTrue(r.json()["ok"])
        habits = self.client.get("/api/habits/manual", params={"course": "PHY"}).json()["habits"]
        self.assertEqual(habits[0]["value"], "中文详细网课")
        self.assertEqual(self.client.get("/api/habits/windows").status_code, 200)
        self.assertEqual(self.client.get("/api/habits/investment").status_code, 200)

    def test_mistakes_and_plan(self):
        body = self.client.get("/api/mistakes", params={"course": "PHY"}).json()
        self.assertEqual(body["mistakes"], [])
        self.assertEqual(self.client.get("/api/mistakes/groups").json()["total"], 0)

        plan = self.client.post(
            "/api/plan",
            json={"week": 1, "perDayMinutes": 60, "mode": "rule", "maxBlockMinutes": 60, "maxBreakMinutes": 5},
        ).json()
        self.assertEqual(plan["source"], "rule")
        self.assertIn("limits", plan)

        failed = self.client.post("/api/plan", json={"week": 1, "mode": "llm"}).json()
        self.assertEqual(failed["source"], "failed")

    def test_unknown_api_is_404_not_spa(self):
        r = self.client.get("/api/nope")
        self.assertEqual(r.status_code, 404)


class WebApiModelTest(unittest.TestCase):
    """用注入的假模型传输验证 ask / stream 两条链路（不联网）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = open_store(self.tmp / "learner.db")
        import_calendar(self.store, AUTUMN_2026)
        register_subject(self.store, "PHY", "大学物理(B)II", ai_enabled=True)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def make_client(self, reply: str):
        from study_core.llm import LlmClient

        return LlmClient(transport=lambda role, messages, json_mode: reply)

    def test_ask(self):
        from study_core.webapi import create_web_app

        app = create_web_app(self.store, client=self.make_client("按 $I=I_0\\cos^2\\theta$ 计算。"))
        c = TestClient(app)
        r = c.post("/api/ask", json={"question": "马吕斯定律", "course": "PHY"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertIn("cos^2", body["answer"])
        self.assertEqual(body["course"], "PHY")
        self.assertIsInstance(body["citations"], list)

    def test_stream_solve(self):
        from study_core.webapi import create_web_app

        app = create_web_app(self.store, client=self.make_client("第一步：已知 $m=1$。"))
        c = TestClient(app)
        r = c.post("/api/stream", json={"question": "求加速度", "course": "PHY"})
        self.assertEqual(r.status_code, 200, r.text)
        text = r.text
        self.assertIn('"type": "meta"', text)
        self.assertIn('"mode": "solve"', text)
        self.assertIn("第一步", text)
        self.assertIn('"type": "done"', text)

    def test_stream_grade(self):
        from study_core.webapi import create_web_app

        reply = (
            '[[META]]{"verdict":"wrong","input_kind":"answer","error_type":"unit",'
            '"cause":"数量级差 1000 倍","hints":["先统一单位"],"related_kps":["量纲"],'
            '"subject_guess":"PHY"}[[/META]]\n'
            "你的答案数量级不对：$1\\,\\mathrm{mm}=10^{-3}\\,\\mathrm{m}$。"
        )
        app = create_web_app(self.store, client=self.make_client(reply))
        c = TestClient(app)
        r = c.post(
            "/api/stream",
            json={"question": "求波长", "myAnswer": "1000 m", "course": "PHY"},
        )
        self.assertEqual(r.status_code, 200, r.text)
        text = r.text
        self.assertIn('"type": "grade"', text)
        self.assertIn('"verdict": "wrong"', text)
        self.assertIn("degraded", text)
        self.assertIn("数量级不对", text)

    def test_course_crud(self):
        from study_core.webapi import create_web_app

        app = create_web_app(self.store)
        c = TestClient(app)
        r = c.patch("/api/courses/PHY", json={"active": False})
        self.assertTrue(r.json()["ok"])
        self.assertFalse(r.json()["subject"]["active"])
        r = c.patch("/api/courses/PHY", json={"active": True, "name": "大学物理"})
        self.assertEqual(r.json()["subject"]["name"], "大学物理")
        r = c.post("/api/courses", json={"code": "NEW", "name": "新课"})
        self.assertEqual(r.json()["subject"]["code"], "NEW")
        r = c.delete("/api/courses/NEW")
        self.assertTrue(r.json()["ok"])
        subs = c.get("/api/courses", params={"includeArchived": "1"}).json()["subjects"]
        self.assertFalse(next(s for s in subs if s["code"] == "NEW")["active"])

    def test_ai_subjects_roundtrip(self):
        from study_core.webapi import create_web_app

        app = create_web_app(self.store)
        c = TestClient(app)
        r = c.put("/api/subjects/ai", json={"codes": ["PHY"]})
        self.assertEqual(r.json()["selected"], ["PHY"])


if __name__ == "__main__":
    unittest.main()
