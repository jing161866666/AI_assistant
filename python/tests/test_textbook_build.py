import sqlite3
import tempfile
import unittest
from pathlib import Path

from study_core.textbook_build import (
    BANK_TITLE,
    build_course_db,
    chunk_text,
    cn_number,
    split_chapters,
)

LONG = "这是一段用于测试的中文正文，讲的是教材内容与例题推导，长度需要超过一百二十个字符，才能被切章逻辑保留下来。" * 6


class SplitTest(unittest.TestCase):
    def test_cn_number(self):
        self.assertEqual(cn_number("十一"), 11)
        self.assertEqual(cn_number("二十"), 20)
        self.assertEqual(cn_number("3"), 3)
        self.assertIsNone(cn_number("X"))

    def test_split_by_section_marks(self):
        text = "\n".join(
            [
                "第一章 绪论 3",
                "§1.1 背景",
                LONG,
                "§1.2 方法",
                LONG,
                "第二章 结论 20",
                "§2.1 总结",
                LONG,
                "§2.2 展望",
                LONG,
            ]
        )
        chapters = split_chapters(text)
        self.assertEqual([c["no"] for c in chapters], [1, 2])
        self.assertIn("绪论", chapters[0]["title"])

    def test_split_by_chapter_titles(self):
        text = "\n".join(["第一章 绪论", LONG, "第二章 方法", LONG])
        chapters = split_chapters(text)
        self.assertEqual([c["no"] for c in chapters], [1, 2])

    def test_no_chapters(self):
        self.assertEqual(split_chapters("只有一段没有章节标题的正文"), [])

    def test_chunk_text(self):
        paras = [LONG for _ in range(4)]
        pieces = chunk_text("\n\n".join(paras), max_len=300)
        self.assertGreaterEqual(len(pieces), 2)
        self.assertTrue(all(len(p) >= 120 for p in pieces))


class BuildTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.course = self.tmp / "课程" / "测试课"
        (self.course / "教材").mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def fake_embed(self, texts):
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    def write_textbook(self):
        text = "\n".join(
            [
                "第一章 绪论 3",
                "§1.1 背景",
                LONG,
                "§1.2 方法",
                LONG,
                "第二章 结论 20",
                "§2.1 总结",
                LONG,
                "§2.2 展望",
                LONG,
            ]
        )
        (self.course / "教材" / "教程.md").write_text(text, encoding="utf-8")

    def test_build_with_vectors(self):
        self.write_textbook()
        out = self.tmp / "textbook"
        result = build_course_db(
            course_dir=self.course,
            code="TST",
            name="测试课",
            out_dir=out,
            embed=self.fake_embed,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["chapters"], 2)
        self.assertGreater(result["chunks"], 0)
        self.assertEqual(result["vectors"], result["chunks"])
        self.assertEqual(result["dim"], 4)

        db = out / "course-tst.db"
        conn = sqlite3.connect(db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM course").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM chapter WHERE chapter_no IS NOT NULL").fetchone()[0], 2)
            n_chunks = conn.execute("SELECT COUNT(*) FROM chunk").fetchone()[0]
            self.assertGreater(n_chunks, 0)
            hit = conn.execute(
                "SELECT c.text FROM chunk_fts JOIN chunk c ON c.id = chunk_fts.rowid WHERE chunk_fts MATCH ?",
                ('"这是一段用于测试的中文正文"',),
            ).fetchone()
            self.assertIsNotNone(hit)
            version = conn.execute("SELECT value FROM meta WHERE key='version'").fetchone()[0]
            self.assertTrue(version)
        finally:
            conn.close()

    def test_build_without_embed(self):
        self.write_textbook()
        result = build_course_db(
            course_dir=self.course, code="NOE", name="无向量", out_dir=self.tmp / "textbook", embed=None
        )
        self.assertEqual(result["vectors"], 0)

    def test_dry_run_writes_nothing(self):
        self.write_textbook()
        out = self.tmp / "textbook"
        result = build_course_db(
            course_dir=self.course, code="DRY", name="dry", out_dir=out, embed=self.fake_embed, dry_run=True
        )
        self.assertTrue(result["dry_run"])
        self.assertGreater(result["chunks"], 0)
        self.assertFalse((out / "course-dry.db").exists())

    def test_filename_chapter_for_slides(self):
        (self.course / "课件").mkdir()
        (self.course / "课件" / "人工智能-第04章-启发式搜索.md").write_text(LONG, encoding="utf-8")
        # 没有教材章标题时改用课件
        (self.course / "教材" / "无章节.md").write_text("没有章节标题的正文 " * 20, encoding="utf-8")
        out = self.tmp / "textbook"
        build_course_db(course_dir=self.course, code="SLD", name="课件课", out_dir=out, embed=self.fake_embed)
        conn = sqlite3.connect(out / "course-sld.db")
        try:
            rows = conn.execute(
                "SELECT DISTINCT chapter_no, title FROM chapter WHERE chapter_no IS NOT NULL"
            ).fetchall()
            self.assertIn((4, "第4章 启发式搜索"), rows)
        finally:
            conn.close()

    def test_bank_built_as_separate_textbook(self):
        (self.course / "题库").mkdir()
        (self.course / "题库" / "题.md").write_text(
            "1．0148：光的干涉实验中，双缝间距 d，屏距 L，求条纹间距。 解：由 Δx = λL/d 得条纹间距与波长成正比，与缝距成反比。",
            encoding="utf-8",
        )
        out = self.tmp / "textbook"
        build_course_db(course_dir=self.course, code="BNK", name="题库课", out_dir=out, embed=self.fake_embed)

        from study_core.bank import lookup_bank
        from study_core.retrieval import open_textbook

        conn = open_textbook(out / "course-bnk.db")
        try:
            bank = lookup_bank(conn, "双缝干涉条纹间距怎么算", [1.0, 0, 0, 0], cache_key="bnk-1")
            self.assertEqual(bank["verdict"], "same")
            self.assertEqual(bank["question"]["qno"], "0148")
            title = conn.execute("SELECT title FROM textbook WHERE title = ?", (BANK_TITLE,)).fetchone()
            self.assertIsNotNone(title)
        finally:
            conn.close()

    def test_rebind_subject(self):
        from study_core.academic import AUTUMN_2026
        from study_core.db import open_store
        from study_core.repo_subject import register_subject
        from study_core.repo_term import import_calendar

        self.write_textbook()
        learner = self.tmp / "learner.db"
        store = open_store(learner)
        import_calendar(store, AUTUMN_2026)
        register_subject(store, "TST", "测试课")
        store.close()

        out = self.tmp / "textbook"
        build_course_db(
            course_dir=self.course,
            code="TST",
            name="测试课",
            out_dir=out,
            embed=self.fake_embed,
            learner_db=learner,
        )
        store = open_store(learner)
        try:
            row = store.one("SELECT textbook_file FROM subject WHERE course_code='TST'")
            self.assertEqual(row["textbook_file"], "course-tst.db")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
