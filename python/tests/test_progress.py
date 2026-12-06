import unittest

from study_core.progress import (
    BeyondItem,
    ChapterOutlineItem as OutlineItem,
    ChapterRow,
    classify_beyond,
    classify_with_status,
    format_chapters,
    learned_chapters,
    max_learned_chapter,
)


OUTLINE = [OutlineItem(1, "绪论"), OutlineItem(2, "静电场"), OutlineItem(3, "恒定磁场")]


class ProgressTest(unittest.TestCase):
    def test_learned_set_and_max(self):
        rows = [
            ChapterRow(1, "done"),
            ChapterRow(2, "done"),
            ChapterRow(3, "learning"),
            ChapterRow(5, "not_started"),
        ]
        self.assertEqual(learned_chapters(rows), {1, 2, 3})
        self.assertEqual(max_learned_chapter(rows), 3)

    def test_gaps_count_as_unlearned(self):
        rows = [ChapterRow(1, "done"), ChapterRow(3, "done")]
        learned = learned_chapters(rows)
        self.assertEqual(max_learned_chapter(rows), 3)
        self.assertNotIn(2, learned)

    def test_empty_progress(self):
        self.assertEqual(learned_chapters([]), set())
        self.assertIsNone(max_learned_chapter([]))


class ClassifyTest(unittest.TestCase):
    def test_beyond_and_learned(self):
        items = [
            BeyondItem("法拉第电磁感应", 3, "第3章"),
            BeyondItem("静电场高斯定理", 2, "第2章"),
        ]
        out = classify_beyond(items, False, {1, 2}, OUTLINE)
        self.assertEqual([b.chapter_no for b in out.beyond], [3])
        self.assertEqual(out.uncertain, [])
        self.assertFalse(out.all_within)

    def test_unlocated_items_only_matter_when_model_says_beyond(self):
        items = [BeyondItem("某个课外方法", None, "")]
        out = classify_beyond(items, False, {1, 2}, OUTLINE)
        self.assertEqual(out.beyond, [])
        self.assertEqual(len(out.uncertain), 1)
        self.assertFalse(out.all_within)

        out = classify_beyond(items, True, {1, 2}, OUTLINE)
        self.assertEqual(out.uncertain, [])
        self.assertTrue(out.all_within)

    def test_outline_external_chapter_is_uncertain(self):
        items = [BeyondItem("第 9 章的方法", 9, "")]
        out = classify_beyond(items, False, {1, 2}, OUTLINE)
        self.assertEqual(out.beyond, [])
        self.assertEqual(out.uncertain[0].chapter_no, None)

    def test_empty_topic_dropped(self):
        out = classify_beyond([BeyondItem("  ", 3, "")], False, {1}, OUTLINE)
        self.assertEqual((out.beyond, out.uncertain), ([], []))


class StatusTest(unittest.TestCase):
    def test_no_progress(self):
        out, status = classify_with_status([], False, set(), OUTLINE)
        self.assertEqual(status, "no-progress")
        self.assertTrue(out.all_within)

    def test_no_outline(self):
        out, status = classify_with_status([], False, {1}, [])
        self.assertEqual(status, "no-outline")
        self.assertTrue(out.all_within)

    def test_ok(self):
        out, status = classify_with_status([], True, {1}, OUTLINE)
        self.assertEqual(status, "ok")
        self.assertTrue(out.all_within)


class FormatTest(unittest.TestCase):
    def test_format_chapters(self):
        self.assertEqual(format_chapters([3, 1, 2]), "第1章、第2章、第3章")
        self.assertEqual(format_chapters([]), "（空）")


if __name__ == "__main__":
    unittest.main()
