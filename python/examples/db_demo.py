"""数据层演示：建库 → 导校历 → 加日程/Todo → 读周视图 → 跑排期。

运行（在 python/ 目录下）：
    python examples/db_demo.py
产物在临时目录里，跑完自动删掉，不碰 data/。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from study_core import (  # noqa: E402
    AUTUMN_2026,
    open_store,
    plan_study,
    read_study_limits,
)
from study_core.repo_schedule import (  # noqa: E402
    add_preference,
    insert_schedule,
    list_capacity,
    list_exceptions,
    list_preferences,
    list_schedules,
    set_capacity,
    week_view,
)
from study_core.repo_subject import register_subject  # noqa: E402
from study_core.repo_term import active_term, import_calendar, teaching_days  # noqa: E402
from study_core.repo_todo import create_todo, plan_lines  # noqa: E402

WEEK_START, WEEK_END = "2026-10-05", "2026-10-11"


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = open_store(Path(tmp) / "learner.db")
        try:
            r = import_calendar(store, AUTUMN_2026)
            print(f"[db] 导入校历：term #{r['term_id']}，事件 {r['events']} 条，教学日 {r['teaching_days']} 天")

            register_subject(store, "PHY", "大学物理(B)II", ai_enabled=True)
            register_subject(store, "CO", "计算机组成原理", ai_enabled=True)

            insert_schedule(
                store,
                title="大学物理(B)II",
                start_time="14:00",
                end_time="15:40",
                weekday=3,
                recurring=True,
                week_start=1,
                week_end=16,
                course_code="PHY",
            )
            insert_schedule(
                store,
                title="计算机组成原理",
                start_time="09:50",
                end_time="12:15",
                weekday=2,
                recurring=True,
                week_start=1,
                week_end=16,
                course_code="CO",
            )
            add_preference(
                store,
                weekday_from=1,
                weekday_to=7,
                mode="avoid",
                start_time="23:30",
                end_time="07:00",
                reason="睡觉",
            )
            set_capacity(store, "study_block_minutes", 60)
            set_capacity(store, "break_minutes", 5)

            create_todo(
                store,
                title="实验报告",
                due_date="2026-10-09",
                est_minutes=90,
                course_code="PHY",
                prefer_window="afternoon",
            )
            print("[todo] 待办：")
            for line in plan_lines(store, "2026-10-05")["lines"]:
                print("  " + line)

            view = week_view(store, WEEK_START, WEEK_END)
            print(f"\n[week] {WEEK_START} ~ {WEEK_END}：冲突 {len(view['conflicts'])} 处")
            for day in view["days"]:
                items = (
                    "、".join(f"{o.start}-{o.end} {o.title}" for o in day["occurrences"]) or "无课"
                )
                free = "、".join(f"{s.start}-{s.end}" for s in day["free"]) or "无空档"
                print(f"  {day['date']}  {items}  | 空档：{free}")

            term = active_term(store)
            plan = plan_study(
                start=WEEK_START,
                end=WEEK_END,
                term=term,
                rows=list_schedules(store),
                exceptions=list_exceptions(store),
                teaching_days=teaching_days(store, WEEK_START, WEEK_END),
                prefs=list_preferences(store),
                limits=read_study_limits(list_capacity(store)),
                weights=[("PHY", 0.6), ("CO", 0.3)],
                names={"PHY": "大学物理(B)II", "CO": "计算机组成原理"},
                per_day_minutes=120,
                courses=["PHY", "CO"],
            )
            print("\n[plan] 规则版排期：")
            for b in plan:
                print(f"  {b.date} {b.start}-{b.end}  {b.minutes:>2} 分钟  [{b.kind}] {b.label}")
        finally:
            store.close()


if __name__ == "__main__":
    main()
