import unittest

from study_core.academic import (
    AUTUMN_2026,
    SEU_CLASS_SLOTS,
    build_teaching_days,
    each_date,
)
from study_core.timeutil import date_of_week, parity_ok, resolve_week, weekday_of


class EachDateTest(unittest.TestCase):
    def test_inclusive_range(self):
        self.assertEqual(
            each_date("2026-09-25", "2026-09-28"),
            ["2026-09-25", "2026-09-26", "2026-09-27", "2026-09-28"],
        )

    def test_single_day(self):
        self.assertEqual(each_date("2026-10-01", "2026-10-01"), ["2026-10-01"])


class WeekMathTest(unittest.TestCase):
    def test_term_start_is_week_one(self):
        self.assertEqual(resolve_week("2026-09-21", AUTUMN_2026.start_date), 1)
        self.assertEqual(resolve_week("2026-09-27", AUTUMN_2026.start_date), 1)
        self.assertEqual(resolve_week("2026-09-28", AUTUMN_2026.start_date), 2)
        self.assertEqual(resolve_week("2026-09-20", AUTUMN_2026.start_date), 0)

    def test_date_of_week(self):
        self.assertEqual(date_of_week("2026-09-21", 1, 1), "2026-09-21")
        self.assertEqual(date_of_week("2026-09-21", 3, 2), "2026-10-06")
        self.assertEqual(date_of_week("2026-09-21", 18, 7), "2027-01-24")

    def test_weekday(self):
        self.assertEqual(weekday_of("2026-09-20"), 7)  # 周日
        self.assertEqual(weekday_of("2026-09-21"), 1)

    def test_parity(self):
        self.assertTrue(parity_ok("all", 3))
        self.assertTrue(parity_ok("odd", 3))
        self.assertFalse(parity_ok("odd", 4))
        self.assertTrue(parity_ok("even", 4))


class TeachingDaysTest(unittest.TestCase):
    def setUp(self):
        self.days = {d.date: d for d in build_teaching_days(AUTUMN_2026)}

    def test_mid_autumn_holiday(self):
        self.assertEqual(self.days["2026-09-25"].kind, "holiday")
        self.assertIn("中秋", self.days["2026-09-25"].note or "")

    def test_national_day_week(self):
        for d in ("2026-10-01", "2026-10-03", "2026-10-07"):
            self.assertEqual(self.days[d].kind, "holiday")

    def test_sports_suspension(self):
        self.assertEqual(self.days["2026-11-05"].kind, "suspended")

    def test_makeup_overrides_win(self):
        # 9/20、10/10 是调休补课日：不在假期区间里，但必须出现且带 week/weekday
        self.assertEqual(self.days["2026-09-20"].kind, "makeup")
        self.assertEqual(self.days["2026-09-20"].week, 3)
        self.assertEqual(self.days["2026-09-20"].weekday, 2)
        self.assertEqual(self.days["2026-10-10"].kind, "makeup")
        self.assertEqual(self.days["2026-10-10"].week, 3)
        self.assertEqual(self.days["2026-10-10"].weekday, 3)

    def test_vacation(self):
        self.assertEqual(self.days["2027-01-25"].kind, "holiday")
        self.assertEqual(self.days["2027-02-21"].kind, "holiday")

    def test_all_days_sorted_and_unique(self):
        dates = [d.date for d in build_teaching_days(AUTUMN_2026)]
        self.assertEqual(dates, sorted(dates))
        self.assertEqual(len(dates), len(set(dates)))


class SlotsTest(unittest.TestCase):
    def test_class_slots_are_ordered(self):
        starts = [s.start for s in SEU_CLASS_SLOTS]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(SEU_CLASS_SLOTS[0].period, 1)


if __name__ == "__main__":
    unittest.main()
