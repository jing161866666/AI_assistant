import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from study_core import course_match, tools
from study_core.academic import AUTUMN_2026
from study_core.db import open_store
from study_core.llm import LlmClient
from study_core.repo_schedule import insert_schedule
from study_core.repo_subject import register_subject
from study_core.repo_term import import_calendar
from study_core.webapi import create_web_app

LIB_SCHEMA = """
CREATE TABLE course (code TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE chapter (id INTEGER PRIMARY KEY, chapter_no INTEGER);
CREATE TABLE chunk (id INTEGER PRIMARY KEY, text TEXT);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""


class MatchUnitTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(course_match.normalize_course_name("大学物理（B）II"), "大学物理(b)2")
        self.assertEqual(course_match.normalize_course_name(" 概率统计-随机过程 "), "概率统计随机过程")

    def test_short_name(self):
        self.assertEqual(course_match.short_name_score("大学物理下", "大物下"), 0.9)
        self.assertEqual(course_match.short_name_score("工科数学分析", "工数"), 0.9)
        self.assertEqual(course_match.short_name_score("编程语言基础", "CPP"), 0.0)
        self.assertEqual(course_match.best_short_name_score("大物下", "大学物理下"), 0.9)

    def test_containment_threshold(self):
        # 太短的词不做包含匹配（「物理」会命中一切）
        self.assertFalse(course_match.containment("大学物理", "大学物理实验"))
        self.assertTrue(course_match.containment("大学物理课程", "大学物理课程实验"))


class MatchTierTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = open_store(self.tmp / "learner.db")
        import_calendar(self.store, AUTUMN_2026)
        register_subject(self.store, "PHY2", "大学物理")
        self.libs = [
            course_match.LibraryRef("PHY2", "大学物理(B)II", "course-phy2.db", 12, 12, 100),
            course_match.LibraryRef("OPTI", "大学物理下", "course-opti.db", 8, 8, 60),
            course_match.LibraryRef("QM", "量子力学", "course-qm.db", 6, 6, 40),
        ]

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_exact_tier(self):
        r = course_match.match_courses(self.store, self.tmp, courses=["大学物理（B）II"], libraries=self.libs)
        m = r["courses"][0]
        self.assertEqual((m["tier"], m["code"], m["needs_confirm"]), ("exact", "PHY2", False))

    def test_short_tier(self):
        r = course_match.match_courses(self.store, self.tmp, courses=["大物下"], libraries=self.libs)
        m = r["courses"][0]
        self.assertEqual((m["tier"], m["code"]), ("short", "OPTI"))
        self.assertFalse(m["needs_confirm"])

    def test_ambiguous_short_needs_confirm(self):
        libs = self.libs + [course_match.LibraryRef("OPT2", "大学物理下(二)", "x.db", 1, 1, 1)]
        r = course_match.match_courses(self.store, self.tmp, courses=["大物下"], libraries=libs)
        m = r["courses"][0]
        self.assertEqual(m["tier"], "short")
        self.assertTrue(m["needs_confirm"])

    def test_model_tier_and_alias(self):
        def matcher(courses, libraries):
            return [{"course": courses[0], "code": "QM", "confidence": 0.72, "reason": "看名字像量子力学"}]

        r = course_match.match_courses(
            self.store, self.tmp, courses=["量子物理导论"], libraries=self.libs, matcher=matcher
        )
        m = r["courses"][0]
        self.assertEqual((m["tier"], m["code"]), ("model", "QM"))
        self.assertTrue(m["needs_confirm"])

        # 模型猜的只写 pending，下次仍然要问
        pending = self.store.one("SELECT status FROM course_alias WHERE alias='量子物理导论'")
        self.assertEqual(pending["status"], "pending")

        # 用户确认后走 alias 档
        course_match.confirm_alias(self.store, "量子物理导论", "QM", True)
        r2 = course_match.match_courses(self.store, self.tmp, courses=["量子物理导论"], libraries=self.libs)
        self.assertEqual(r2["courses"][0]["tier"], "alias")
        self.assertFalse(r2["courses"][0]["needs_confirm"])

    def test_none_tier_without_model(self):
        r = course_match.match_courses(
            self.store, self.tmp, courses=["量子物理导论"], libraries=self.libs, use_model=False
        )
        self.assertEqual(r["courses"][0]["tier"], "none")


class ToolsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = open_store(self.tmp / "learner.db")
        import_calendar(self.store, AUTUMN_2026)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_schedule_add_view(self):
        out = tools.run_tool(
            self.store,
            "schedule_add",
            {"title": "打球", "category": "life", "start_time": "18:00", "end_time": "19:00", "weekday": 3},
        )
        self.assertTrue(out["ok"])
        view = tools.run_tool(self.store, "schedule_view", {"from": "2026-09-23"})
        blocks = view["days"][0]["blocks"]
        self.assertEqual([b["title"] for b in blocks], ["打球"])
        self.assertEqual(view["days"][0]["weekday"], "三")

    def test_find_free_and_plan(self):
        free = tools.run_tool(self.store, "schedule_find_free", {"from": "2026-09-23", "min_minutes": 60})
        self.assertTrue(free["days"][0]["slots"])
        plan = tools.run_tool(
            self.store, "schedule_plan_study", {"from": "2026-09-23", "to": "2026-09-23", "minutes_per_day": 60}
        )
        self.assertGreaterEqual(len(plan["blocks"]), 1)

    def test_apply_plan_skips_clash(self):
        tools.run_tool(
            self.store,
            "schedule_add",
            {"title": "占位", "category": "life", "start_time": "07:00", "end_time": "08:00", "weekday": 3},
        )
        out = tools.run_tool(
            self.store,
            "schedule_apply_plan",
            {
                "blocks": [
                    {"date": "2026-09-23", "start": "07:00", "end": "07:50", "title": "冲突块"},
                    {"date": "2026-09-23", "start": "09:00", "end": "09:50", "title": "可用块"},
                ]
            },
        )
        self.assertEqual(len(out["ids"]), 1)
        self.assertEqual(len(out["skipped"]), 1)
        self.assertIn("重叠", out["skipped"][0]["reason"])

    def test_preference(self):
        out = tools.run_tool(
            self.store, "preference_set", {"weekday_from": 1, "weekday_to": 7, "start_time": "12:00", "end_time": "13:30", "mode": "avoid", "reason": "午休"}
        )
        self.assertTrue(out["ok"])

    def test_unknown_tool(self):
        with self.assertRaises(ValueError):
            tools.run_tool(self.store, "nope", {})


class ToolsEndpointTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = open_store(self.tmp / "learner.db")
        import_calendar(self.store, AUTUMN_2026)
        register_subject(self.store, "PHY2", "大学物理")
        self.textbook = self.tmp / "textbook"
        self.textbook.mkdir()
        conn = sqlite3.connect(self.textbook / "course-phy2.db")
        conn.executescript(LIB_SCHEMA)
        conn.execute("INSERT INTO course VALUES ('PHY2','大学物理')")
        conn.execute("INSERT INTO chapter (id, chapter_no) VALUES (1, 1)")
        conn.execute("INSERT INTO chunk (id, text) VALUES (1, '正文')")
        conn.commit()
        conn.close()
        self.client = TestClient(create_web_app(self.store, textbook_dir=self.textbook))

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def test_tool_endpoint(self):
        r = self.client.post(
            "/api/tools/schedule_add",
            json={"title": "打球", "category": "life", "start_time": "18:00", "end_time": "19:00", "weekday": 3},
        )
        self.assertTrue(r.json()["ok"], r.text)
        view = self.client.post("/api/tools/schedule_view", json={"from": "2026-09-23"}).json()
        self.assertEqual(view["result"]["days"][0]["blocks"][0]["title"], "打球")
        bad = self.client.post("/api/tools/nope", json={})
        self.assertEqual(bad.status_code, 400)

    def test_subjects_match_endpoint(self):
        body = self.client.get("/api/subjects/match", params={"model": "0"}).json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["libraries"][0]["code"], "PHY2")

        # 课表里只有课程名，没有教材库同名时走 short 档
        insert_schedule(
            self.store,
            title="大学物理（B）II",
            category="academic",
            start_time="08:00",
            end_time="09:00",
            weekday=1,
            recurring=True,
            week_start=1,
            week_end=16,
        )
        body = self.client.get("/api/subjects/match", params={"model": "0"}).json()
        hit = next(c for c in body["courses"] if c["name"] == "大学物理（B）II")
        self.assertIn(hit["tier"], ("exact", "short"))

    def test_alias_endpoint(self):
        r = self.client.post(
            "/api/subjects/alias", json={"alias": "量子物理导论", "code": "QM", "accepted": True}
        )
        self.assertTrue(r.json()["ok"])
        row = self.store.one("SELECT status, source FROM course_alias WHERE alias='量子物理导论'")
        self.assertEqual((row["status"], row["source"]), ("confirmed", "user"))

    def test_timetable_match_uses_libraries(self):
        body = self.client.post(
            "/api/timetable/match", json={"titles": ["大学物理"]}
        ).json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["candidates"][0]["code"], "PHY2")
        self.assertEqual(body["matches"][0]["tier"], "exact")


if __name__ == "__main__":
    unittest.main()
