import unittest

from study_core.academic import AUTUMN_2026, build_teaching_days
from study_core.models import Preference, ProposedBlock, ScheduleRow, TodoItem
from study_core.planning import (
    ProposalOptions,
    parse_investment,
    plan_study,
    split_minutes,
    tasks_for_day,
    validate_proposal,
)
from study_core.schedule import expand_occurrences
from study_core.timeutil import to_min

TERM = AUTUMN_2026
DAYS = build_teaching_days(TERM)


def base_rows():
    rows = [
        ScheduleRow(
            id=1,
            title="大学物理(B)II",
            start_time="14:00",
            end_time="15:40",
            weekday=3,
            recurring=True,
            week_start=1,
            week_end=18,
            course_code="PHY",
        )
    ]
    for w in (2, 3):
        rows.append(
            ScheduleRow(
                id=10 + w,
                title="睡觉",
                start_time="23:30",
                end_time="07:00",
                weekday=w,
                recurring=True,
                week_start=1,
                week_end=18,
                category="rest",
            )
        )
    return rows


def occs_for(start="2026-09-21", end="2026-09-25"):
    return expand_occurrences(TERM, base_rows(), (), DAYS, start=start, end=end)


class SplitTest(unittest.TestCase):
    def test_even_split(self):
        self.assertEqual(
            split_minutes([("A", 1.0), ("B", 1.0)], 50), [("A", 25), ("B", 25)]
        )

    def test_remainder_goes_to_largest_first(self):
        out = dict(split_minutes([("A", 0.6), ("B", 0.3)], 100))
        self.assertEqual(out, {"A": 67, "B": 33})
        self.assertEqual(sum(out.values()), 100)

    def test_zero_total_or_zero_weight(self):
        self.assertEqual(split_minutes([("A", 1.0)], 0), [])
        self.assertEqual(split_minutes([("A", 0.0)], 100), [])


class InvestmentTest(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(parse_investment("40%"), 0.4)
        self.assertEqual(parse_investment("0.4"), 0.4)
        self.assertEqual(parse_investment("高"), 0.6)
        self.assertEqual(parse_investment("水"), 0.0)
        self.assertIsNone(parse_investment("随便"))

    def test_clamped(self):
        self.assertEqual(parse_investment("120%"), 1.0)
        self.assertEqual(parse_investment("3"), 1.0)


class TasksForDayTest(unittest.TestCase):
    def test_review_capped_at_half_day(self):
        occs = occs_for()
        tasks = tasks_for_day(
            occs, "2026-09-23", 120, weights=[("PHY", 1.0)], allow={"PHY"}, names={"PHY": "大学物理"}
        )
        # 有课日：预习（课前）+ 复习（课后）+ 剩余作业
        self.assertEqual([t.kind for t in tasks], ["preview", "review", "practice"])
        self.assertEqual(tasks[0].minutes, 25)
        self.assertEqual(tasks[1].minutes, 50)
        self.assertEqual(tasks[2].minutes, 45)
        self.assertIn("大学物理", tasks[0].label)
        self.assertIn("大学物理", tasks[1].label)
        # 预习必须在 14:00 前结束，复习必须在 15:40 后开始
        self.assertEqual(tasks[0].latest, 14 * 60)
        self.assertEqual(tasks[1].earliest, 15 * 60 + 40)

    def test_no_class_goes_to_practice(self):
        occs = occs_for()
        tasks = tasks_for_day(occs, "2026-09-24", 120, weights=[("PHY", 1.0)], allow={"PHY"})
        self.assertEqual([t.kind for t in tasks], ["practice"])
        self.assertEqual(tasks[0].minutes, 120)

    def test_netcourse_label(self):
        occs = occs_for()
        tasks = tasks_for_day(
            occs, "2026-09-24", 100, weights=[("PHY", 1.0)], netcourses={"PHY"}
        )
        self.assertEqual(tasks[0].kind, "netcourse")
        self.assertIn("看网课", tasks[0].label)

    def test_no_weights_falls_back(self):
        tasks = tasks_for_day([], "2026-09-24", 90, weights=[])
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].kind, "study")
        self.assertEqual(tasks[0].minutes, 90)


class PlanStudyTest(unittest.TestCase):
    def test_blocks_stay_in_free_slots(self):
        blocks = plan_study(
            start="2026-09-23",
            end="2026-09-23",
            term=TERM,
            rows=base_rows(),
            teaching_days=DAYS,
            weights=[("PHY", 1.0)],
            names={"PHY": "大学物理"},
            per_day_minutes=300,
            min_chunk=25,
            max_chunk=60,
            courses=["PHY"],
        )
        self.assertGreater(len(blocks), 0, "没排出块")
        for b in blocks:
            self.assertLessEqual(b.minutes, 60)
            self.assertGreaterEqual(b.minutes, 25)
        # 预习只能在 14:00 上课前，复习只能在 15:40 下课后
        previews = [b for b in blocks if b.kind == "preview"]
        reviews = [b for b in blocks if b.kind == "review"]
        self.assertTrue(previews, "没排课前预习")
        self.assertTrue(reviews, "没排课后复习")
        for b in previews:
            self.assertLessEqual(to_min(b.end), 14 * 60)
        for b in reviews:
            self.assertGreaterEqual(to_min(b.start), 15 * 60 + 40)

    def test_week_cap_limits_total(self):
        blocks = plan_study(
            start="2026-09-21",
            end="2026-09-25",
            term=TERM,
            rows=base_rows(),
            teaching_days=DAYS,
            weights=[("PHY", 1.0)],
            per_day_minutes=120,
            week_cap=60,
            min_chunk=25,
            courses=["PHY"],
        )
        self.assertLessEqual(sum(b.minutes for b in blocks), 60)

    def test_no_class_day_gets_practice(self):
        blocks = plan_study(
            start="2026-09-24",
            end="2026-09-24",
            term=TERM,
            rows=base_rows(),
            teaching_days=DAYS,
            weights=[("PHY", 1.0)],
            per_day_minutes=60,
            min_chunk=25,
            courses=["PHY"],
        )
        self.assertEqual(blocks[0].kind, "practice")
        self.assertEqual(blocks[0].minutes, 60)


class ValidateProposalTest(unittest.TestCase):
    def setUp(self):
        self.occs = occs_for()
        self.opts = ProposalOptions(
            start="2026-09-21",
            end="2026-09-25",
            per_day_minutes=300,
            min_chunk=25,
            max_chunk=60,
        )

    def run_guard(self, blocks, todos=(), prefs=(), opts=None):
        return validate_proposal(
            blocks,
            opts=opts or self.opts,
            occs=self.occs,
            todos=list(todos),
            prefs=list(prefs),
        )

    def test_accepts_valid_block(self):
        res = self.run_guard([ProposedBlock("2026-09-23", "16:00", "16:50", task="刷题")])
        self.assertEqual(len(res.accepted), 1)
        self.assertEqual(res.accepted[0].minutes, 50)
        self.assertEqual(res.rejected, [])

    def test_rejects_overlap_with_class(self):
        res = self.run_guard([ProposedBlock("2026-09-23", "14:30", "15:20", task="刷题")])
        self.assertEqual(res.accepted, [])
        self.assertIn("重叠", res.rejected[0].why)

    def test_rejects_out_of_range(self):
        res = self.run_guard([ProposedBlock("2026-09-28", "16:00", "16:50", task="刷题")])
        self.assertIn("不在排期区间", res.rejected[0].why)

    def test_rejects_too_short(self):
        res = self.run_guard([ProposedBlock("2026-09-23", "16:00", "16:20", task="刷题")])
        self.assertIn("短于最小块 25 分钟", res.rejected[0].why)

    def test_rejects_too_long(self):
        res = self.run_guard([ProposedBlock("2026-09-23", "16:00", "17:10", task="刷题")])
        self.assertIn("超过单次上限 60 分钟", res.rejected[0].why)

    def test_rejects_quiet_window(self):
        prefs = [Preference(weekday_from=3, weekday_to=3, start_time="19:00", end_time="22:00", reason="晚上不想学")]
        res = self.run_guard([ProposedBlock("2026-09-23", "19:00", "19:50", task="刷题")], prefs=prefs)
        self.assertIn("不想学的时段", res.rejected[0].why)

    def test_rejects_outside_free(self):
        res = self.run_guard([ProposedBlock("2026-09-24", "23:00", "23:50", task="刷题")])
        self.assertIn("不可用时段", res.rejected[0].why)

    def test_daily_cap(self):
        opts = ProposalOptions(
            start="2026-09-21", end="2026-09-25", per_day_minutes=100, min_chunk=25, max_chunk=60
        )
        res = self.run_guard(
            [
                ProposedBlock("2026-09-21", "07:00", "08:00", task="A"),
                ProposedBlock("2026-09-21", "08:00", "09:00", task="B"),
            ],
            opts=opts,
        )
        self.assertEqual(len(res.accepted), 1)
        self.assertIn("超过每日上限 100", res.rejected[0].why)

    def test_class_minutes_count_toward_daily_cap(self):
        # 09-23 上课 100 分钟；per_day 120 → 再排 50 分钟就超
        opts = ProposalOptions(
            start="2026-09-21", end="2026-09-25", per_day_minutes=120, min_chunk=25, max_chunk=60
        )
        res = self.run_guard(
            [ProposedBlock("2026-09-23", "07:00", "07:50", task="A")], opts=opts
        )
        self.assertEqual(res.accepted, [])
        self.assertIn("上课 100 分钟", res.rejected[0].why)

    def test_preview_must_end_before_class(self):
        # 09-23 的 PHY 课 14:00-15:40：预习排在课后空档必须被拒
        res = self.run_guard(
            [ProposedBlock("2026-09-23", "15:45", "16:10", task="PHY：预习", course_code="PHY", kind="preview")]
        )
        self.assertEqual(res.accepted, [])
        self.assertIn("预习必须在", res.rejected[0].why)

    def test_review_must_start_after_class(self):
        res = self.run_guard(
            [ProposedBlock("2026-09-23", "07:00", "07:50", task="PHY：复习", course_code="PHY", kind="review")]
        )
        self.assertEqual(res.accepted, [])
        self.assertIn("复习必须等", res.rejected[0].why)

    def test_lab_data_must_follow_lab(self):
        rows = base_rows() + [
            ScheduleRow(
                id=99,
                title="大学物理实验",
                start_time="16:00",
                end_time="17:00",
                weekday=3,
                recurring=True,
                week_start=1,
                week_end=18,
                course_code="PHY",
            )
        ]
        occs = expand_occurrences(
            TERM, rows, (), DAYS, start="2026-09-21", end="2026-09-25"
        )
        opts = ProposalOptions(
            start="2026-09-21", end="2026-09-25", per_day_minutes=600, min_chunk=25, max_chunk=60
        )
        before = validate_proposal(
            [ProposedBlock("2026-09-23", "13:00", "13:50", task="PHY：实验数据处理", course_code="PHY")],
            opts=opts,
            occs=occs,
        )
        self.assertEqual(before.accepted, [])
        self.assertIn("实验数据处理必须等", before.rejected[0].why)
        after = validate_proposal(
            [ProposedBlock("2026-09-23", "17:05", "17:55", task="PHY：实验数据处理", course_code="PHY")],
            opts=opts,
            occs=occs,
        )
        self.assertEqual(len(after.accepted), 1)
        self.assertIn("实验数据处理", after.accepted[0].task)

    def test_same_day_overlap_rejected(self):
        res = self.run_guard(
            [
                ProposedBlock("2026-09-23", "16:00", "16:50", task="A"),
                ProposedBlock("2026-09-23", "16:30", "17:20", task="B"),
            ]
        )
        self.assertEqual(len(res.accepted), 1)
        self.assertIn("与同一天已接受的其他块重叠", res.rejected[0].why)

    def test_todo_deadline_is_strict(self):
        todo = TodoItem(id=1, title="实验报告", due_date="2026-09-23", est_minutes=60)
        res = self.run_guard([ProposedBlock("2026-09-23", "16:00", "16:50", task="写报告", todo_id=1)], todos=[todo])
        self.assertIn("必须在截止日之前完成", res.rejected[0].why)

    def test_todo_prefer_window(self):
        todo = TodoItem(id=2, title="背单词", due_date="2026-09-25", est_minutes=60, prefer_window="morning")
        res = self.run_guard([ProposedBlock("2026-09-23", "16:00", "16:50", task="背单词", todo_id=2)], todos=[todo])
        self.assertIn("期望在 上午 06:00-12:00 完成", res.rejected[0].why)

    def test_todo_course_mismatch(self):
        todo = TodoItem(id=3, title="作业", due_date="2026-09-25", est_minutes=60, course_code="PHY")
        res = self.run_guard(
            [ProposedBlock("2026-09-23", "16:00", "16:50", task="作业", todo_id=3, course_code="CO")],
            todos=[todo],
        )
        self.assertIn("不能排成 CO", res.rejected[0].why)

    def test_unknown_todo(self):
        res = self.run_guard([ProposedBlock("2026-09-23", "16:00", "16:50", task="x", todo_id=99)])
        self.assertIn("清单里没有 #99", res.rejected[0].why)

    def test_todo_block_split_by_max_chunk(self):
        todo = TodoItem(id=4, title="实验报告", due_date="2026-09-25", est_minutes=90)
        res = self.run_guard(
            [ProposedBlock("2026-09-23", "16:00", "17:30", task="写报告", todo_id=4)],
            todos=[todo],
        )
        self.assertEqual([(a.start, a.end, a.minutes) for a in res.accepted], [("16:00", "16:45", 45), ("16:45", "17:30", 45)])
        self.assertEqual(res.todo_shortfall, [])

    def test_todo_shortfall(self):
        todo = TodoItem(id=5, title="读论文", due_date="2026-09-25", est_minutes=120)
        res = self.run_guard(
            [ProposedBlock("2026-09-23", "16:00", "17:00", task="读论文", todo_id=5)],
            todos=[todo],
        )
        self.assertEqual(len(res.accepted), 1)
        self.assertEqual(len(res.todo_shortfall), 1)
        self.assertEqual((res.todo_shortfall[0].planned, res.todo_shortfall[0].needed), (60, 120))


if __name__ == "__main__":
    unittest.main()
