"""核心数据结构：与 TS 版 `src/schedule/types.ts` 一一对应的 dataclass。

约定：
- 时间一律用 "HH:MM" 字符串，日期一律用 "YYYY-MM-DD" 字符串（与前端/数据库一致）。
- 这里是纯数据，不做校验、不碰数据库；校验在 schedule.py / planning.py。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Category = Literal["academic", "life", "work", "rest", "plan"]
Parity = Literal["all", "odd", "even"]
Flexibility = Literal[0, 1, 2]
OverrideKind = Literal["holiday", "suspended", "makeup"]
ExceptionKind = Literal["cancel", "reschedule", "extra"]
ChapterStatus = Literal["not_started", "learning", "done"]


@dataclass(slots=True)
class ClassSlot:
    """作息表里的一节课。"""

    period: int
    start: str
    end: str


@dataclass(slots=True)
class PeriodEvent:
    """校历里的一段时间（节假日、校运会、考试周、寒暑假）。"""

    kind: str
    start: str
    end: str
    name: str
    study_allowed: bool
    suppress_classes: bool
    day_kind: OverrideKind | None = None


@dataclass(slots=True)
class DayOverride:
    """某一天的例外：放假 / 停课 / 调休补课。"""

    date: str
    kind: OverrideKind
    week: int | None = None
    weekday: int | None = None
    note: str | None = None


@dataclass(slots=True)
class AcademicTerm:
    name: str
    start_date: str
    total_weeks: int
    events: tuple[PeriodEvent, ...] = ()
    overrides: tuple[DayOverride, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(slots=True)
class TeachingDay:
    """逐日的教学状态（由 build_teaching_days 生成，或从库里的 teaching_day 读出）。"""

    date: str
    kind: OverrideKind
    week: int | None = None
    weekday: int | None = None
    note: str | None = None


@dataclass(slots=True)
class ScheduleRow:
    """一行日程（数据库 `schedule` 表）。"""

    id: int
    title: str
    start_time: str
    end_time: str
    type: str = "course"
    category: Category = "academic"
    source: str = "manual"
    course_code: str | None = None
    teacher: str | None = None
    weekday: int | None = None
    date: str | None = None
    location: str | None = None
    recurring: bool = False
    week_start: int = 1
    week_end: int = 16
    week_parity: Parity = "all"
    flexibility: Flexibility = 0
    intent: str | None = None
    energy: str | None = None
    locked: bool = False
    priority: int = 0
    raw_text: str | None = None


@dataclass(slots=True)
class ExceptionRow:
    """`schedule_exception` 表：停课 / 调课 / 加课。"""

    id: int
    date: str
    kind: ExceptionKind
    schedule_id: int | None = None
    new_date: str | None = None
    new_start: str | None = None
    new_end: str | None = None
    note: str | None = None


@dataclass(slots=True)
class Occurrence:
    """展开到具体某一天的一个时间块。"""

    schedule_id: int
    date: str
    start: str
    end: str
    minutes: int
    title: str
    category: Category = "academic"
    type: str = "course"
    course_code: str | None = None
    flexibility: Flexibility = 0
    locked: bool = False
    intent: str | None = None
    from_exception: bool = False
    from_makeup: bool = False


@dataclass(slots=True)
class Slot:
    """空闲时段。penalty>0 表示落在用户说「不想学」的时段里。"""

    start: str
    end: str
    minutes: int
    penalty: int = 0
    reason: str | None = None


@dataclass(slots=True)
class QuietWindow:
    """用户明确说不想学的时段（硬排除用）。"""

    weekday: int
    start_min: int
    end_min: int
    label: str
    weekday_to: int | None = None


@dataclass(slots=True)
class Preference:
    """`time_preference` 表：avoid（不想学）/ prefer（想学）。"""

    weekday_from: int
    weekday_to: int
    mode: Literal["avoid", "prefer"] = "avoid"
    applies_to: str = "any"
    start_time: str | None = None
    end_time: str | None = None
    strength: int = 1
    reason: str | None = None
    id: int = 0


@dataclass(slots=True)
class CapacityRule:
    """`capacity_rule` 表：单次学习/休息、每日/每周学习上限。"""

    period: Literal["day", "week"]
    metric: str
    max_value: int | None = None
    min_value: int | None = None
    note: str | None = None
    id: int = 0


@dataclass(slots=True)
class Conflict:
    a: int
    b: int
    date: str
    overlap_start: str
    overlap_end: str
    detail: str


@dataclass(slots=True)
class TodoItem:
    """`todo` 表里未完成的一条任务。截止日与期望时段都是排期硬约束。"""

    id: int
    title: str
    due_date: str
    est_minutes: int
    course_code: str | None = None
    prefer_window: str = "any"


@dataclass(slots=True)
class ProposedBlock:
    """模型提出的一块学习安排（进入校验前）。"""

    date: str
    start: str
    end: str
    task: str = ""
    course_code: str | None = None
    kind: str = "study"
    source_kind: str = "none"
    source_ref: str = ""
    reason: str = ""
    todo_id: int | None = None


@dataclass(slots=True)
class AcceptedBlock:
    date: str
    start: str
    end: str
    minutes: int
    course_code: str | None
    kind: str
    task: str
    source_kind: str
    source_ref: str
    reason: str
    todo_id: int | None


@dataclass(slots=True)
class RejectedBlock:
    block: ProposedBlock
    why: str


@dataclass(slots=True)
class TodoShortfall:
    """排进了方案但总时长不够：必须让用户看见，不能假装完成。"""

    todo_id: int
    title: str
    due_date: str
    planned: int
    needed: int


@dataclass(slots=True)
class GuardResult:
    accepted: list[AcceptedBlock] = field(default_factory=list)
    rejected: list[RejectedBlock] = field(default_factory=list)
    todo_shortfall: list[TodoShortfall] = field(default_factory=list)
