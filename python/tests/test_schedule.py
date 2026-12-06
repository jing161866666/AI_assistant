import unittest

from study_core.academic import AUTUMN_2026, build_teaching_days
from study_core.models import ExceptionRow, Preference, ScheduleRow
from study_core.schedule import (
    busy_intervals_of,
    conflicts_for,
    detect_conflicts,
    expand_occurrences,
    free_slots,
    quiet_windows_for,
    validate_schedule_values,
    window_of,
)
from study_core.timeutil import to_min

TERM = AUTUMN_2026
DAYS = build_teaching_days(TERM)


def phy_row(**over):
    base = dict(
        id=1,
        title="大学物理(B)II",
        start_time="14:00",
        end_time="15:40",
        weekday=3,
        recurring=True,
        week_start=1,
        week_end=1,
        course_code="PHY",
    )
    base.update(over)
    return ScheduleRow(**base)


def sleep_rows():
    return [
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
        for w in (2, 3)
    ]


def expand(rows, start="2026-09-21", end="2026-09-27", exceptions=()):
    return expand_occurrences(TERM, rows, exceptions, DAYS, start=start, end=end)


class ExpandTest(unittest.TestCase):
    def test_recurring_week_range(self):
        occs = expand([phy_row()])
        self.assertEqual([o.date for o in occs], ["2026-09-23"])

        later = expand([phy_row()], start="2026-09-28", end="2026-10-04")
        self.assertEqual(later, [])

    def test_single_day_row(self):
        row = ScheduleRow(
            id=2,
            title="兼职",
            start_time="18:00",
            end_time="20:00",
            recurring=False,
            date="2026-09-24",
            week_start=1,
            week_end=1,
        )
        occs = expand([row])
        self.assertEqual([(o.date, o.start, o.end) for o in occs], [("2026-09-24", "18:00", "20:00")])

    def test_holiday_has_no_classes(self):
        row = phy_row(weekday=4, week_start=1, week_end=18, id=3)  # 周四
        # 09-30 是周三、10-01/10-02 周四是国庆假期 → 这一周没有课
        self.assertEqual(expand([row], start="2026-09-30", end="2026-10-02"), [])
        # 假期结束后的周四恢复上课
        occs = expand([row], start="2026-10-08", end="2026-10-09")
        self.assertEqual([o.date for o in occs], ["2026-10-08"])

    def test_makeup_day_uses_target_week_and_weekday(self):
        row = phy_row(weekday=2, week_start=3, week_end=3, id=4)
        occs = expand([row], start="2026-09-20", end="2026-09-20")
        self.assertEqual(len(occs), 1)
        self.assertTrue(occs[0].from_makeup)
        self.assertEqual(occs[0].title, "大学物理(B)II")

    def test_cancel_and_reschedule_and_extra(self):
        rows = [phy_row(weekday=3)]
        excs = [
            ExceptionRow(id=1, kind="cancel", date="2026-09-23", schedule_id=1),
            ExceptionRow(
                id=2,
                kind="reschedule",
                date="2026-09-23",
                schedule_id=1,
                new_date="2026-09-24",
                new_start="10:00",
                new_end="11:00",
            ),
            ExceptionRow(
                id=3, kind="extra", date="2026-09-29", new_start="09:00", new_end="10:00", note="补一节"
            ),
        ]
        occs = expand(rows, end="2026-09-30", exceptions=excs)
        self.assertEqual(
            [(o.date, o.start, o.end, o.from_exception) for o in occs],
            [
                ("2026-09-24", "10:00", "11:00", True),
                ("2026-09-29", "09:00", "10:00", True),
            ],
        )
        self.assertEqual(occs[1].title, "补一节")

    def test_parity_and_week_range(self):
        odd = phy_row(week_parity="odd", week_start=1, week_end=3, id=5)
        occs = expand([odd], start="2026-09-21", end="2026-10-11")
        # 第 3 周周三（10-07）在国庆假期里，由 10-10 调休补上
        self.assertEqual([o.date for o in occs], ["2026-09-23", "2026-10-10"])
        self.assertTrue(occs[1].from_makeup)

    def test_sorted_by_date_and_time(self):
        rows = [
            ScheduleRow(
                id=6,
                title="晚课",
                start_time="19:00",
                end_time="20:30",
                weekday=3,
                recurring=True,
                week_start=1,
                week_end=1,
            ),
            phy_row(weekday=3, week_start=1, week_end=1, id=7),
        ]
        occs = expand(rows)
        self.assertEqual([o.title for o in occs], ["大学物理(B)II", "晚课"])


class BusyTest(unittest.TestCase):
    def test_cross_midnight_splits_into_two_days(self):
        row = ScheduleRow(
            id=20,
            title="睡觉",
            start_time="23:30",
            end_time="07:00",
            weekday=3,
            recurring=True,
            week_start=1,
            week_end=1,
            category="rest",
        )
        occs = expand([row])
        self.assertEqual(occs[0].minutes, to_min("07:00") - to_min("23:30"))
        self.assertEqual(busy_intervals_of(occs, "2026-09-23"), [(1410, 1440)])
        self.assertEqual(busy_intervals_of(occs, "2026-09-24"), [(0, 420)])


class FreeSlotTest(unittest.TestCase):
    def setUp(self):
        self.rows = [phy_row()] + sleep_rows()
        self.occs = expand(self.rows)

    def test_free_slots_exclude_class_and_sleep(self):
        slots = free_slots(self.occs, "2026-09-23")
        self.assertEqual([(s.start, s.end) for s in slots], [("07:00", "14:00"), ("15:40", "23:30")])

    def test_min_minutes_filter(self):
        slots = free_slots(self.occs, "2026-09-23", min_minutes=200)
        self.assertEqual([(s.start, s.end) for s in slots], [("07:00", "14:00"), ("15:40", "23:30")])
        slots = free_slots(self.occs, "2026-09-23", min_minutes=600)
        self.assertEqual(slots, [])

    def test_avoid_preference_adds_penalty(self):
        prefs = [
            Preference(
                weekday_from=3,
                weekday_to=3,
                mode="avoid",
                start_time="19:00",
                end_time="22:00",
                strength=2,
                reason="晚上不想学",
            )
        ]
        slots = free_slots(self.occs, "2026-09-23", prefs)
        evening = [s for s in slots if s.start == "15:40"][0]
        self.assertEqual(evening.penalty, 20)
        self.assertIn("晚上不想学", evening.reason or "")
        morning = [s for s in slots if s.start == "07:00"][0]
        self.assertEqual(morning.penalty, 0)

    def test_quiet_windows(self):
        prefs = [
            Preference(
                weekday_from=1,
                weekday_to=5,
                mode="avoid",
                start_time="12:00",
                end_time="13:30",
                reason="午休",
            ),
            Preference(weekday_from=1, weekday_to=2, mode="prefer", start_time="19:00"),
        ]
        quiet = quiet_windows_for(prefs, "2026-09-23")
        self.assertEqual(len(quiet), 1)
        self.assertEqual((quiet[0].start_min, quiet[0].end_min), (720, 810))
        self.assertIn("午休", quiet[0].label)

    def test_study_allowed_false_on_vacation(self):
        from study_core.schedule import study_allowed_events

        self.assertTrue(study_allowed_events(TERM.events, "2026-12-01"))
        self.assertFalse(study_allowed_events(TERM.events, "2027-02-01"))


class ConflictTest(unittest.TestCase):
    def test_overlap_detected(self):
        rows = [
            ScheduleRow(
                id=1,
                title="A",
                start_time="14:00",
                end_time="15:40",
                weekday=3,
                recurring=True,
                week_start=1,
                week_end=1,
            ),
            ScheduleRow(
                id=2,
                title="B",
                start_time="15:00",
                end_time="16:00",
                weekday=3,
                recurring=True,
                week_start=1,
                week_end=1,
            ),
        ]
        occs = expand(rows)
        conflicts = detect_conflicts(occs)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].overlap_start, "15:00")
        self.assertEqual(conflicts[0].overlap_end, "15:40")
        self.assertIn("重叠 40 分钟", conflicts[0].detail)

    def test_touching_blocks_are_not_conflicts(self):
        rows = [
            ScheduleRow(
                id=1,
                title="A",
                start_time="14:00",
                end_time="15:00",
                weekday=3,
                recurring=True,
                week_start=1,
                week_end=1,
            ),
            ScheduleRow(
                id=2,
                title="B",
                start_time="15:00",
                end_time="16:00",
                weekday=3,
                recurring=True,
                week_start=1,
                week_end=1,
            ),
        ]
        self.assertEqual(detect_conflicts(expand(rows)), [])

    def test_conflicts_for_one_row(self):
        rows = [
            phy_row(weekday=3, week_start=1, week_end=1, id=1),
            ScheduleRow(
                id=2,
                title="B",
                start_time="15:00",
                end_time="16:00",
                weekday=3,
                recurring=True,
                week_start=1,
                week_end=1,
            ),
        ]
        found = conflicts_for(TERM, rows, [], DAYS, 1)
        self.assertEqual(len(found), 1)


class ValidateValuesTest(unittest.TestCase):
    base = dict(
        title="线性代数",
        start_time="10:00",
        end_time="11:00",
        recurring=False,
        date="2026-09-23",
        category="life",
        week_parity="all",
        flexibility=0,
    )

    def check(self, **over):
        values = dict(self.base)
        values.update(over)
        return validate_schedule_values(values, TERM.total_weeks)

    def test_ok(self):
        self.assertEqual(self.check(), [])

    def test_empty_title(self):
        self.assertIn("标题不能为空", self.check(title="   "))

    def test_long_title(self):
        self.assertIn("标题最多 40 个字", self.check(title="长" * 41))

    def test_bad_time(self):
        self.assertIn("开始时间要写成 HH:MM（00:00–23:59）", self.check(start_time="24:00"))

    def test_same_start_end(self):
        self.assertIn(
            "开始时间与结束时间不能相同（跨午夜请让结束时间早于开始时间）",
            self.check(start_time="10:00", end_time="10:00"),
        )

    def test_recurring_needs_weekday(self):
        self.assertIn(
            "每周重复的日程必须指定星期几（1=周一 … 7=周日）",
            self.check(recurring=True, weekday=0),
        )

    def test_week_range(self):
        self.assertIn("起始周不能小于第 1 周", self.check(recurring=True, weekday=1, week_start=0, week_end=3))
        self.assertIn("起始周不能大于结束周", self.check(recurring=True, weekday=1, week_start=5, week_end=3))
        self.assertIn(
            f"结束周不能超过本学期总周数（{TERM.total_weeks}）",
            self.check(recurring=True, weekday=1, week_start=1, week_end=99),
        )

    def test_fake_date(self):
        self.assertIn(
            "一次性日程必须指定真实日期 YYYY-MM-DD（例如 2026-09-07）", self.check(date="2026-02-30")
        )

    def test_enum_fields(self):
        self.assertTrue(any("类别只能是" in e for e in self.check(category="study")))
        self.assertIn("单双周只能是 all / odd / even", self.check(week_parity="sometimes"))
        self.assertIn("可动性只能是 0 / 1 / 2", self.check(flexibility=3))


class WindowTest(unittest.TestCase):
    def test_recurring_window(self):
        row = phy_row(week_start=1, week_end=3)
        self.assertEqual(window_of(TERM, row), ("2026-09-21", "2026-10-11"))

    def test_one_off_window(self):
        row = ScheduleRow(
            id=9, title="x", start_time="10:00", end_time="11:00", date="2026-09-24", recurring=False
        )
        self.assertEqual(window_of(TERM, row), ("2026-09-24", "2026-09-24"))


if __name__ == "__main__":
    unittest.main()
