import json
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from study_core.academic import AUTUMN_2026
from study_core.db import open_store
from study_core.llm import LlmClient
from study_core.repo_conversation import get_turn, list_turns, save_turn
from study_core.repo_subject import register_subject
from study_core.repo_term import import_calendar
from study_core.webapi import create_web_app

TEXTBOOK_SCHEMA = """
CREATE TABLE textbook (id INTEGER PRIMARY KEY, title TEXT);
CREATE TABLE chapter (id INTEGER PRIMARY KEY, textbook_id INTEGER, title TEXT, chapter_no INTEGER);
CREATE TABLE chunk (
  id INTEGER PRIMARY KEY, textbook_id INTEGER, chapter_id INTEGER,
  seq INTEGER, page_from INTEGER, page_to INTEGER, text TEXT, n_chars INTEGER
);
CREATE VIRTUAL TABLE chunk_fts USING fts5(text, tokenize='unicode61 remove_diacritics 2');
CREATE TABLE chunk_vec (chunk_id INTEGER PRIMARY KEY, dim INTEGER NOT NULL, vec BLOB NOT NULL);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def vec(*xs: float) -> bytes:
    return struct.pack(f"<{len(xs)}f", *xs)


class ExtrasTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.textbook_dir = self.tmp / "textbook"
        self.textbook_dir.mkdir()
        self.store = open_store(self.tmp / "learner.db")
        import_calendar(self.store, AUTUMN_2026)
        self.make_textbook()
        register_subject(self.store, "PHY", "大学物理(B)II", textbook_file="course-phy.db", ai_enabled=True)
        self.client = TestClient(create_web_app(self.store, textbook_dir=self.textbook_dir))

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    # ── 教材库 / 题库 ───────────────────────────────
    def make_textbook(self):
        conn = sqlite3.connect(self.textbook_dir / "course-phy.db")
        conn.executescript(TEXTBOOK_SCHEMA)
        conn.execute("INSERT INTO textbook (id, title) VALUES (1, '大学物理')")
        conn.execute("INSERT INTO textbook (id, title) VALUES (2, '清华题库')")
        conn.execute("INSERT INTO chapter (id, textbook_id, title, chapter_no) VALUES (1,1,'第11章 光的干涉',11)")
        rows = [
            (1, 1, "第11章 光的干涉 薄膜干涉的条纹间距公式", 101),
            (
                2,
                2,
                "1．0148：光的干涉实验中，双缝间距 d，屏距 L，求条纹间距。 解：由 Δx = λL/d 得条纹间距与波长成正比，与缝距成反比。",
                200,
            ),
        ]
        for cid, tb, text, page in rows:
            conn.execute(
                "INSERT INTO chunk VALUES (?,?,?,?,?,?,?,?)",
                (cid, tb, 1 if tb == 1 else None, cid, page, page, text, len(text)),
            )
            conn.execute("INSERT INTO chunk_fts (rowid, text) VALUES (?,?)", (cid, text))
        conn.execute("INSERT INTO chunk_vec VALUES (1, 4, ?)", (vec(1, 0, 0, 0),))
        conn.execute("INSERT INTO chunk_vec VALUES (2, 4, ?)", (vec(1, 0, 0, 0),))
        conn.execute("INSERT INTO meta (key, value) VALUES ('version','2026.1')")
        conn.commit()
        conn.close()

    def test_bank_lookup_and_prompt(self):
        from study_core.bank import bank_prompt_block, classify_score, lookup_bank
        from study_core.retrieval import open_textbook

        self.assertEqual(classify_score(0.95), "same")
        self.assertEqual(classify_score(0.85), "close")
        self.assertEqual(classify_score(0.5), "none")

        conn = open_textbook(self.textbook_dir / "course-phy.db")
        try:
            bank = lookup_bank(conn, "双缝干涉条纹间距怎么算", [1.0, 0, 0, 0], cache_key="t1")
        finally:
            conn.close()
        self.assertEqual(bank["verdict"], "same")
        self.assertEqual(bank["question"]["qno"], "0148")
        block = bank_prompt_block(bank)
        self.assertIn("命中且有答案", block)
        self.assertIn("0148", block)

    # ── 科目路由 ────────────────────────────────────
    def test_router(self):
        from study_core.router import Candidate, match_guess, resolve_route

        cands = [Candidate("PHY", "大学物理(B)II", 3, True, 12), Candidate("CO", "计算机组成原理", None, True, 8)]
        self.assertEqual(match_guess("PHY", cands).code, "PHY")
        self.assertEqual(match_guess("大学物理（B）II", cands).code, "PHY")
        self.assertEqual(match_guess("物理 PHY", cands).code, "PHY")
        self.assertIsNone(match_guess("unsure", cands))
        self.assertIsNone(match_guess("化学", cands))
        route = resolve_route(cands, {"code": "PHY", "name": "大学物理(B)II"}, "CO")
        self.assertTrue(route["mismatch"])
        self.assertEqual(route["code"], "CO")

    # ── 对话落库 ────────────────────────────────────
    def test_conversation_turn(self):
        turn = save_turn(
            self.store,
            course="PHY",
            kind="grade",
            question="求波长",
            answer="详细解答",
            student_input="1000 m",
            grade={"verdict": "wrong"},
        )
        got = get_turn(self.store, turn["assistantMessageId"])
        self.assertEqual(got["answer"], "详细解答")
        self.assertEqual(got["meta"]["kind"], "grade")
        self.assertEqual(got["meta"]["grade"]["verdict"], "wrong")
        self.assertEqual(len(list_turns(self.store, "PHY")), 1)

    # ── 课表导入 ────────────────────────────────────
    def test_timetable_normalize_and_apply(self):
        from study_core.timetable import normalize_rows

        rows, dropped = normalize_rows(
            [
                {"title": "大学物理", "weekday": 1, "start": "09:50", "end": "11:25"},
                {"title": "", "weekday": 1, "start": "09:50", "end": "11:25"},
                {"title": "坏时间", "weekday": 2, "start": "25:00", "end": "26:00"},
                {"title": "重复", "weekday": 1, "start": "09:50", "end": "11:25"},
                {"title": "重复", "weekday": 1, "start": "09:50", "end": "11:25"},
            ]
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(dropped), 3)

        body = {"rows": rows}
        first = self.client.post("/api/timetable/apply", json=body).json()
        self.assertEqual(first["written"], 2)
        second = self.client.post("/api/timetable/apply", json=body).json()
        self.assertEqual(second["written"], 0)
        self.assertEqual(len(second["skipped"]), 2)

    def test_timetable_parse_with_model(self):
        reply = json.dumps(
            {
                "courses": [
                    {"title": "大学物理(B)II", "weekday": 1, "start": "09:50", "end": "11:25", "location": "教四-202"}
                ]
            }
        )
        app = create_web_app(self.store, textbook_dir=self.textbook_dir, client=LlmClient(transport=lambda *a: reply))
        c = TestClient(app)
        out = c.post("/api/timetable/parse", json={"text": "周一 3-4 节 大学物理"}).json()
        self.assertTrue(out["ok"])
        self.assertEqual(out["rows"][0]["title"], "大学物理(B)II")
        self.assertEqual(out["dropped"], [])

    # ── 抽取 ────────────────────────────────────────
    def test_todo_extract(self):
        reply = json.dumps(
            {
                "todos": [
                    {"title": "实验报告", "detail": "不少于 2000 字", "due_date": "2026-12-10", "course": "大学物理(B)II"},
                    {"title": "坏日期", "detail": None, "due_date": "2026-02-30", "course": None},
                ]
            }
        )
        app = create_web_app(self.store, textbook_dir=self.textbook_dir, client=LlmClient(transport=lambda *a: reply))
        c = TestClient(app)
        out = c.post("/api/todos/extract", json={"text": "周五前交实验报告"}).json()
        self.assertEqual(len(out["todos"]), 2)
        self.assertEqual(out["todos"][0]["course_code"], "PHY")
        self.assertIsNone(out["todos"][1]["due_date"])  # 假日期按没识别到处理

    def test_habit_extract_and_reject(self):
        reply = json.dumps(
            {
                "habits": [
                    {"dimension": "study_time", "key": "时段:21-24", "value": "看网课", "snippet": "晚上看网课"},
                    {"dimension": "bad_dim", "key": "x", "value": "y"},
                    {"dimension": "learn_method", "key": "阶段:第11章", "value": "随便看看"},
                ],
                "enough_evidence": True,
            }
        )
        app = create_web_app(self.store, textbook_dir=self.textbook_dir, client=LlmClient(transport=lambda *a: reply))
        c = TestClient(app)
        out = c.post(
            "/api/habits/extract",
            json={
                "text": "我一般晚上 21 点到 24 点看中文详细网课，白天做题效率低，喜欢先看网课再刷题。",
                "course": "PHY",
            },
        ).json()
        self.assertEqual(len(out["habits"]), 1)  # 非法维度与非法 learn_method 被丢
        self.assertEqual(out["rebuild"]["habits"], 1)

        habits = c.get("/api/habits", params={"course": "PHY"}).json()["habits"]
        self.assertEqual(len(habits), 1)
        r = c.post(f"/api/habits/{habits[0]['id']}/reject", params={"course": "PHY"})
        self.assertTrue(r.json()["ok"])
        self.assertEqual(c.get("/api/habits", params={"course": "PHY"}).json()["habits"], [])

    def test_window_parse(self):
        from study_core.extractors import parse_window_key

        self.assertEqual(parse_window_key("时段:21-24"), (21 * 60, 24 * 60))
        self.assertEqual(parse_window_key("21:00-23:00"), (21 * 60, 23 * 60))
        self.assertEqual(parse_window_key("21点-23点"), (21 * 60, 23 * 60))
        self.assertIsNone(parse_window_key("随便"))

    # ── 错题 / 图片 ──────────────────────────────────
    def test_mistake_create_text(self):
        out = self.client.post(
            "/api/mistakes", json={"title": "薄膜干涉", "course": "PHY", "error_type": "concept"}
        ).json()
        self.assertTrue(out["ok"])
        mid = out["mistake"]["id"]
        self.assertEqual(out["mistake"]["error_type"], "concept")
        self.assertEqual(self.client.get("/api/mistakes", params={"course": "PHY"}).json()["mistakes"][0]["id"], mid)
        self.assertTrue(self.client.delete(f"/api/mistakes/{mid}").json()["ok"])

    def test_turns_endpoint(self):
        turn = save_turn(
            self.store, course="PHY", kind="solve", question="q", answer="a"
        )
        got = self.client.get(f"/api/turns/{turn['assistantMessageId']}").json()
        self.assertEqual(got["turn"]["answer"], "a")
        listed = self.client.get("/api/turns", params={"course": "PHY"}).json()["turns"]
        self.assertEqual(len(listed), 1)


class CliTest(unittest.TestCase):
    def test_init_creates_db_and_term(self):
        from study_core import cli
        from study_core.db import open_store

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "data" / "learner.db"
            self.assertEqual(cli.main(["init", "--db", str(db)]), 0)
            self.assertTrue(db.exists())
            store = open_store(db)
            try:
                self.assertEqual(int(store.one("SELECT COUNT(*) c FROM term")["c"]), 1)
                self.assertEqual(int(store.one("SELECT COUNT(*) c FROM class_slot")["c"]), 13)
                self.assertGreater(int(store.one("SELECT COUNT(*) c FROM teaching_day")["c"]), 40)
            finally:
                store.close()

    def test_doctor_runs(self):
        from study_core import cli

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "learner.db"
            cli.main(["init", "--db", str(db)])
            rc = cli.main(["doctor", "--db", str(db)])
            self.assertIn(rc, (0, 1))


if __name__ == "__main__":
    unittest.main()
