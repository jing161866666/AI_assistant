import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path

from study_core.retrieval import (
    Hit,
    blob_to_vec,
    cosine,
    fuse,
    fts_search,
    fts_terms,
    merge_course_hits,
    open_textbook,
    retrieve,
    substring_search,
    textbook_info,
    vec_search,
)

SCHEMA = """
CREATE TABLE textbook (id INTEGER PRIMARY KEY, title TEXT);
CREATE TABLE chapter (
  id INTEGER PRIMARY KEY, textbook_id INTEGER, title TEXT, chapter_no INTEGER
);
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


class RetrievalTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "course-phy.db"
        conn = sqlite3.connect(self.path)
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO textbook (id, title) VALUES (1, '大学物理')")
        conn.execute("INSERT INTO chapter (id, textbook_id, title, chapter_no) VALUES (1,1,'第11章 光的干涉',11)")
        conn.execute("INSERT INTO chapter (id, textbook_id, title, chapter_no) VALUES (2,1,'第13章 热力学',13)")
        rows = [
            (1, 1, "薄膜 干涉 的 条纹间距 公式", 101),
            (2, 2, "热力学 第二定律 与 熵", 210),
            (3, None, "python list comprehension 习题", None),
            # 连续中文：unicode61 会把它当成一个 token，FTS 查不到「干涉」，靠 LIKE 兜底
            (4, 1, "薄膜干涉的条纹间距公式", 102),
        ]
        for cid, ch, text, page in rows:
            conn.execute(
                "INSERT INTO chunk (id, textbook_id, chapter_id, seq, page_from, page_to, text, n_chars) VALUES (?,?,?,?,?,?,?,?)",
                (cid, 1, ch, cid, page, page, text, len(text)),
            )
            conn.execute("INSERT INTO chunk_fts (rowid, text) VALUES (?, ?)", (cid, text))
        conn.execute("INSERT INTO chunk_vec VALUES (1, 4, ?)", (vec(1, 0, 0, 0),))
        conn.execute("INSERT INTO chunk_vec VALUES (2, 4, ?)", (vec(0, 1, 0, 0),))
        conn.execute("INSERT INTO chunk_vec VALUES (3, 4, ?)", (vec(0, 0, 1, 0),))
        conn.execute("INSERT INTO chunk_vec VALUES (4, 4, ?)", (vec(0.5, 0.5, 0, 0),))
        conn.execute("INSERT INTO meta (key, value) VALUES ('version', '2026.1')")
        conn.commit()
        conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def open(self):
        return open_textbook(self.path)

    def test_terms(self):
        self.assertEqual(fts_terms("薄膜干涉"), ['"薄膜"', '"膜干"', '"干涉"'])
        self.assertEqual(fts_terms("python list"), ['"python"', '"list"'])
        self.assertEqual(fts_terms("！！"), [])

    def test_fts_and_gating(self):
        conn = self.open()
        try:
            hits = fts_search(conn, "干涉")
            self.assertEqual([h.chunk_id for h in hits], [1])
            self.assertEqual(hits[0].chapter, "第11章 光的干涉")

            self.assertEqual(fts_search(conn, "干涉", learned={13}), [])
            # 空集合：只剩题库切片（chapter_no 为空），ASCII 词走整词匹配
            self.assertEqual([h.chunk_id for h in fts_search(conn, "python", learned=set())], [3])
            # None：不过滤
            self.assertEqual(len(fts_search(conn, "干涉", learned=None)), 1)
        finally:
            conn.close()

    def test_substring_fallback_catches_unspaced_chinese(self):
        conn = self.open()
        try:
            # 连续中文段 FTS 查不到，但 LIKE 能召回
            self.assertEqual(fts_search(conn, "条纹间距", learned=None), [])
            ids = [h.chunk_id for h in substring_search(conn, "条纹间距")]
            self.assertEqual(ids, [1, 4])
        finally:
            conn.close()

    def test_vec_search(self):
        conn = self.open()
        try:
            qv = [1.0, 0.0, 0.0, 0.0]
            hits = vec_search(conn, qv, k=2)
            self.assertEqual(hits[0].chunk_id, 1)
            self.assertAlmostEqual(hits[0].score, 1.0, places=3)
            self.assertEqual(blob_to_vec(vec(1, 0, 0, 0), 4), [1.0, 0.0, 0.0, 0.0])
            self.assertAlmostEqual(cosine(qv, qv), 1.0)
        finally:
            conn.close()

    def test_fuse_and_retrieve(self):
        a = [Hit(1, "a", score=0.9), Hit(2, "b", score=0.5)]
        b = [Hit(2, "b", score=0.8), Hit(3, "c", score=0.4)]
        fused = fuse(a, b, k=3)
        self.assertEqual([h.chunk_id for h in fused], [2, 1, 3])
        self.assertIn("全文", fused[0].via)
        self.assertIn("向量", fused[0].via)

        conn = self.open()
        try:
            hits = retrieve(conn, "干涉", [1.0, 0.0, 0.0, 0.0], k=2)
            self.assertEqual(hits[0].chunk_id, 1)
        finally:
            conn.close()

    def test_merge_course_hits(self):
        merged = merge_course_hits(
            [[Hit(1, "x", file="a.db")], [Hit(1, "y", file="b.db")]], k=5
        )
        self.assertEqual(len(merged), 2)  # 不同库的同号 chunk 不是同一条
        self.assertAlmostEqual(merged[0].score, round(1 / 61, 5))

    def test_merge_dedupes_same_key(self):
        merged = merge_course_hits(
            [[Hit(1, "x", file="a.db")], [Hit(1, "x2", file="a.db")]], k=5
        )
        self.assertEqual(len(merged), 1)
        self.assertIn("跨库", merged[0].via)

    def test_textbook_info(self):
        conn = self.open()
        try:
            info = textbook_info(conn)
        finally:
            conn.close()
        self.assertEqual(info, {"ok": True, "chunks": 4, "version": "2026.1"})


if __name__ == "__main__":
    unittest.main()
