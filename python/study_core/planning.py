"""排期：把学习任务塞进空档（plan_study），以及校验模型给出的方案（validate_proposal）。

对应 TS 版两处：
- `src/schedule/service.ts` → splitMinutes / tasksForDay / planStudy
- `src/schedule/plan-llm.ts` → validateProposal / inferSourceKind

硬约束（必须等于 / 不能重叠）只能写代码，这里是它们的 Python 实现；
模型的判断留在提示词里，不在这里。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from .models import (
    AcceptedBlock,
    CapacityRule,
    ExceptionRow,
    GuardResult,
    Occurrence,
    Preference,
    ProposedBlock,
    RejectedBlock,
    ScheduleRow,
    Slot,
    TeachingDay,
    TodoItem,
    TodoShortfall,
)
from .schedule import (
    busy_intervals_of,
    expand_occurrences,
    free_slots,
    quiet_windows_for,
    read_study_limits,
    slot_segments,
    study_allowed_events,
)
from .timeutil import add_days, hhmm_ok, parse_date, resolve_week, to_min, to_time

DEFAULT_MAX_BLOCK_MINUTES = 60
DEFAULT_MAX_BREAK_MINUTES = 5

PREFER_WINDOWS: tuple[tuple[str, str, int, int], ...] = (
    ("any", "任意时段", 0, 24 * 60),
    ("morning", "上午 06:00-12:00", 6 * 60, 12 * 60),
    ("afternoon", "下午 12:00-18:00", 12 * 60, 18 * 60),
    ("evening", "晚上 18:00-24:00", 18 * 60, 24 * 60),
)

_WINDOW_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


# ───────────────────────── 投入占比 ─────────────────────────

_ZH_WEIGHT = {"高": 0.6, "多": 0.6, "中": 0.3, "一般": 0.2, "低": 0.1, "少": 0.1, "水": 0.0}


def parse_investment(value: str) -> float | None:
    """把 0.4 / 40% / 高 / 中 / 低 / 一般 / 水 归一化成 0–1；读不出来返回 None（不猜）。"""

    s = str(value or "").strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%", s)
    if m:
        return max(0.0, min(1.0, float(m.group(1)) / 100))
    m = re.fullmatch(r"(\d+(?:\.\d+)?)", s)
    if m:
        return max(0.0, min(1.0, float(m.group(1))))
    for word, w in _ZH_WEIGHT.items():
        if word in s:
            return w
    return None


def split_minutes(
    weights: Sequence[tuple[str, float]], total: int
) -> list[tuple[str, int]]:
    """按权重把分钟数分给若干科目（最大余数法，总和精确等于 total）。"""

    usable = [(code, w) for code, w in weights if w > 0]
    if not usable or total <= 0:
        return []
    weight_sum = sum(w for _, w in usable)
    raw = [(code, int(total * w / weight_sum)) for code, w in usable]
    left = total - sum(m for _, m in raw)
    i = 0
    while left > 0:
        code, m = raw[i % len(raw)]
        raw[i % len(raw)] = (code, m + 1)
        left -= 1
        i += 1
    return raw


# ───────────────────────── 每天排什么 ─────────────────────────


@dataclass(slots=True)
class StudyTask:
    course_code: str | None
    kind: str  # review | practice | netcourse | study
    label: str
    minutes: int


def tasks_for_day(
    occs: Sequence[Occurrence],
    date: str,
    minutes: int,
    *,
    weights: Sequence[tuple[str, float]],
    names: Mapping[str, str] | None = None,
    netcourses: Iterable[str] = (),
    pending: Sequence[str] = (),
    allow: set[str] | None = None,
    min_chunk: int = 25,
) -> list[StudyTask]:
    """当天该排什么：

    - 当天有课 → 优先「温习课上内容」（按投入占比分），但最多占当天一半；
    - 当天没课 → 作业 / 看网课（有可用网课的科目排「看网课」）。
    """

    if minutes <= 0:
        return []
    names = names or {}
    net = {c.upper() for c in netcourses}

    def in_allow(code: str) -> bool:
        return allow is None or code.upper() in allow

    weight_of = {c.upper(): w for c, w in weights}

    def label(code: str) -> str:
        return names.get(code.upper(), code)

    today_classes = [o for o in occs if o.date == date and o.category == "academic"]
    review_codes: list[str] = []
    for o in today_classes:
        c = (o.course_code or "").upper()
        if c and in_allow(c) and c not in review_codes:
            review_codes.append(c)
    for c in pending:
        code = c.upper()
        if in_allow(code) and code not in review_codes:
            review_codes.append(code)

    if review_codes:
        weighted = [(c, weight_of.get(c, 0.0)) for c in review_codes]
        weighted = [(c, w) for c, w in weighted if w > 0]
        if weighted:
            review_budget = max(0, (minutes // 2 // min_chunk) * min_chunk)
            rest = minutes - review_budget
            tasks = [
                StudyTask(
                    course_code=c,
                    kind="review",
                    label=f"温习课上内容：{label(c)}",
                    minutes=m,
                )
                for c, m in split_minutes(weighted, review_budget)
            ]
            if rest >= min_chunk:
                others = [(c, w) for c, w in weights if w > 0 and in_allow(c)]
                if others:
                    for c, m in split_minutes(others, rest):
                        is_net = c.upper() in net
                        tasks.append(
                            StudyTask(
                                course_code=c,
                                kind="netcourse" if is_net else "practice",
                                label=(
                                    f"看网课 + 做配套练习：{label(c)}"
                                    if is_net
                                    else f"做作业 / 刷题：{label(c)}"
                                ),
                                minutes=m,
                            )
                        )
            return tasks

    parts = [(c, w) for c, w in weights if w > 0 and in_allow(c)]
    if not parts:
        return [StudyTask(None, "study", "自主学习（未设置科目投入占比）", minutes)]
    out: list[StudyTask] = []
    for c, m in split_minutes(parts, minutes):
        is_net = c.upper() in net
        out.append(
            StudyTask(
                course_code=c,
                kind="netcourse" if is_net else "practice",
                label=(
                    f"看网课 + 做配套练习：{label(c)}" if is_net else f"做作业 / 刷题：{label(c)}"
                ),
                minutes=m,
            )
        )
    return out


# ───────────────────────── 自动排期（规则版） ─────────────────────────


@dataclass(slots=True)
class PlannedBlock:
    date: str
    start: str
    end: str
    minutes: int
    course_code: str | None = None
    kind: str = "study"
    label: str = ""


def _windows_from_prefs(prefs: Sequence[Preference]) -> list[tuple[int, int]]:
    """把「偏好时段」（time_preference.mode='prefer'）转成排期用的窗口。"""

    out: list[tuple[int, int]] = []
    for p in prefs:
        if p.mode != "prefer":
            continue
        s = to_min(p.start_time) if p.start_time else 0
        e = to_min(p.end_time) if p.end_time else 24 * 60
        if e > s:
            out.append((s, e))
    return out


def plan_study(
    *,
    start: str,
    end: str,
    term,
    rows: Sequence[ScheduleRow],
    exceptions: Sequence[ExceptionRow] = (),
    teaching_days: Sequence[TeachingDay] = (),
    prefs: Sequence[Preference] = (),
    limits: tuple[int, int] | None = None,
    weights: Sequence[tuple[str, float]] = (),
    names: Mapping[str, str] | None = None,
    netcourses: Iterable[str] = (),
    per_day_minutes: int,
    week_cap: int | None = None,
    min_chunk: int = 25,
    max_chunk: int | None = None,
    max_block_minutes: int | None = None,
    max_break_minutes: int | None = None,
    allow_penalty: bool = False,
    use_preferences: bool = True,
    courses: Sequence[str] | None = None,
) -> list[PlannedBlock]:
    """规则版排期：把每天的任务塞进当天空档。

    硬规则：绝不占用已排的块，绝不占用 avoid 偏好时段；
    软规则：单次不超上限、块间休息不超上限、每日/每周总量受限。
    """

    max_block, max_break = limits or (DEFAULT_MAX_BLOCK_MINUTES, DEFAULT_MAX_BREAK_MINUTES)
    block_cap = max(min_chunk, max_block_minutes or max_block)
    chunk_cap = max(min_chunk, min(max_chunk or block_cap, block_cap))
    break_min = max(0, max_break_minutes if max_break_minutes is not None else max_break)
    windows = _windows_from_prefs(prefs) if use_preferences else []
    allow = {c.upper() for c in courses} if courses else None

    occs = expand_occurrences(
        term, rows, exceptions, teaching_days, start=start, end=end
    )
    out: list[PlannedBlock] = []
    week_used: dict[int, int] = {}
    pending_review: set[str] = set()

    d = start
    while parse_date(d) <= parse_date(end):
        if not study_allowed_events(term.events, d):
            d = add_days(d, 1)
            continue
        wk = resolve_week(d, term.start_date)
        used_week = week_used.get(wk, 0)
        remaining = per_day_minutes
        if week_cap is not None:
            remaining = min(remaining, week_cap - used_week)
        if remaining <= 0:
            d = add_days(d, 1)
            continue

        slots: list[Slot] = [
            s
            for s in free_slots(occs, d, prefs, min_minutes=min_chunk)
            if allow_penalty or s.penalty == 0
        ]
        slots.sort(key=lambda s: to_min(s.start))

        if use_preferences:
            tasks = tasks_for_day(
                occs,
                d,
                remaining,
                weights=weights,
                names=names,
                netcourses=netcourses,
                pending=sorted(pending_review),
                allow=allow,
                min_chunk=min_chunk,
            )
        else:
            tasks = [StudyTask(None, "study", "", remaining)]
        if not tasks:
            d = add_days(d, 1)
            continue

        placed = 0
        ti = 0
        for slot in slots:
            segs = slot_segments(to_min(slot.start), to_min(slot.end), windows, min_chunk)
            for seg_s, seg_e, _pref in segs:
                cursor = seg_s
                while cursor + min_chunk <= seg_e and ti < len(tasks):
                    task = tasks[ti]
                    room = min(seg_e - cursor, chunk_cap, task.minutes)
                    if room < min_chunk:
                        break
                    block = PlannedBlock(
                        date=d,
                        start=to_time(cursor),
                        end=to_time(cursor + room),
                        minutes=room,
                    )
                    if use_preferences:
                        block.course_code = task.course_code
                        block.kind = task.kind
                        block.label = task.label
                    out.append(block)
                    placed += room
                    task.minutes -= room
                    cursor += room + break_min
                    if task.minutes < min_chunk:
                        ti += 1
                if ti >= len(tasks):
                    break
            week_used[wk] = used_week + placed
            if ti >= len(tasks):
                break

        # 没排完的复习任务记成欠账，第二天优先补
        for t in tasks:
            if t.kind != "review" or not t.course_code:
                continue
            code = t.course_code.upper()
            if t.minutes >= min_chunk:
                pending_review.add(code)
            else:
                pending_review.discard(code)

        d = add_days(d, 1)

    return out


# ───────────────────────── 期望时段 ─────────────────────────


def normalize_prefer_window(raw: object) -> str:
    v = str(raw or "").strip().lower()
    if not v or v == "any":
        return "any"
    if any(key == v for key, _, _, _ in PREFER_WINDOWS):
        return v
    m = _WINDOW_RE.fullmatch(v)
    if not m:
        raise ValueError("期望时段只能是 any/morning/afternoon/evening 或 HH:MM-HH:MM")
    s = to_min(f"{m.group(1)}:{m.group(2)}")
    e = to_min(f"{m.group(3)}:{m.group(4)}")
    if s >= e:
        raise ValueError("期望时段的开始时间要早于结束时间")
    return v


def prefer_window_range(window: str) -> tuple[int, int] | None:
    for key, _, start, end in PREFER_WINDOWS:
        if key == window:
            return None if key == "any" else (start, end)
    m = _WINDOW_RE.fullmatch(window or "")
    if not m:
        return None
    return (
        to_min(f"{m.group(1)}:{m.group(2)}"),
        to_min(f"{m.group(3)}:{m.group(4)}"),
    )


def prefer_window_label(window: str) -> str:
    for key, label, _, _ in PREFER_WINDOWS:
        if key == window:
            return label
    return f"自定义 {window}"


# ───────────────────────── 方案校验（模型出的块） ─────────────────────────

_SOURCE_REF_BOOK = re.compile(r"题库|教辅|参考书|教材|第\s*\d+\s*章|习题")
_SOURCE_AI = re.compile(r"生成|出题|自拟|我来出")


def infer_source_kind(
    task: str, source_ref: str, given: str, resource_titles: Sequence[str] = ()
) -> str:
    """模型常不填 source_kind（返回 none），按内容补齐标签，不改任务内容。"""

    if given and given != "none":
        return given
    text = f"{task} {source_ref}"
    if any(t and t in text for t in resource_titles):
        return "existing"
    if _SOURCE_REF_BOOK.search(text):
        return "reference_book"
    if _SOURCE_AI.search(text):
        return "ai_generated"
    return "none"


@dataclass(slots=True)
class ProposalOptions:
    start: str
    end: str
    per_day_minutes: int
    min_chunk: int
    max_chunk: int
    week_cap: int | None = None
    tolerance: int = 5


def validate_proposal(
    proposal: Sequence[ProposedBlock],
    *,
    opts: ProposalOptions,
    occs: Sequence[Occurrence],
    todos: Sequence[TodoItem] = (),
    prefs: Sequence[Preference] = (),
    resource_titles: Sequence[str] = (),
) -> GuardResult:
    """硬约束校验：模型提出的每一块都要过这里，不通过就带人话原因退回。"""

    tol = opts.tolerance
    per_day: dict[str, int] = {}
    used_per_day: dict[str, list[tuple[int, int]]] = {}
    week_used: dict[str, int] = {}
    result = GuardResult()
    todo_map = {t.id: t for t in todos}
    planned_by_todo: dict[int, int] = {}

    ordered = sorted(proposal, key=lambda b: (b.date, b.start))

    # Todo 块超过单次上限时由代码切开，而不是整块丢掉（纯算术拆分）
    expanded: list[ProposedBlock] = []
    for b in ordered:
        if b.todo_id is not None and _HHMM_RE.fullmatch(b.start) and _HHMM_RE.fullmatch(b.end):
            total = to_min(b.end) - to_min(b.start)
            if total > opts.max_chunk + tol:
                n = -(-total // opts.max_chunk)  # ceil
                base = total // n
                if base >= opts.min_chunk:
                    cur = to_min(b.start)
                    for i in range(n):
                        length = to_min(b.end) - cur if i == n - 1 else base
                        expanded.append(
                            ProposedBlock(
                                date=b.date,
                                start=to_time(cur),
                                end=to_time(cur + length),
                                task=b.task,
                                course_code=b.course_code,
                                kind=b.kind,
                                source_kind=b.source_kind,
                                source_ref=b.source_ref,
                                reason=b.reason,
                                todo_id=b.todo_id,
                            )
                        )
                        cur += length
                    continue
        expanded.append(b)

    for b in expanded:
        if not b.date or not b.start or not b.end:
            result.rejected.append(RejectedBlock(b, "日期或时间格式不对（要 YYYY-MM-DD / HH:MM）"))
            continue
        if not _HHMM_RE.fullmatch(b.start) or not _HHMM_RE.fullmatch(b.end):
            result.rejected.append(
                RejectedBlock(b, f"时间格式不对（要 HH:MM，收到 {b.start}-{b.end}）")
            )
            continue
        if b.date < opts.start or b.date > opts.end:
            result.rejected.append(
                RejectedBlock(b, f"不在排期区间 {opts.start}~{opts.end} 内")
            )
            continue
        s, e = to_min(b.start), to_min(b.end)
        minutes = e - s
        if minutes < opts.min_chunk:
            result.rejected.append(
                RejectedBlock(b, f"只有 {minutes} 分钟，短于最小块 {opts.min_chunk} 分钟")
            )
            continue
        if minutes > opts.max_chunk + tol:
            result.rejected.append(
                RejectedBlock(b, f"{minutes} 分钟超过单次上限 {opts.max_chunk} 分钟")
            )
            continue

        todo = todo_map.get(b.todo_id) if b.todo_id is not None else None
        if b.todo_id is not None and todo is None:
            result.rejected.append(
                RejectedBlock(
                    b,
                    f"清单里没有 #{b.todo_id} 这条未完成任务（可能已完成、已删除，或编号写错）",
                )
            )
            continue
        if todo is not None:
            if b.date >= todo.due_date:
                result.rejected.append(
                    RejectedBlock(
                        b,
                        f"「{todo.title}」截止 {todo.due_date}，必须在截止日之前完成；"
                        f"排在 {b.date} 已经来不及",
                    )
                )
                continue
            window = prefer_window_range(todo.prefer_window)
            if window is not None and (s < window[0] or e > window[1]):
                result.rejected.append(
                    RejectedBlock(
                        b,
                        f"「{todo.title}」期望在 {prefer_window_label(todo.prefer_window)} 完成，"
                        f"{b.start}-{b.end} 不在这个时段",
                    )
                )
                continue
            if (
                todo.course_code
                and b.course_code
                and b.course_code.upper() != todo.course_code.upper()
            ):
                result.rejected.append(
                    RejectedBlock(
                        b,
                        f"「{todo.title}」属于 {todo.course_code}，不能排成 {b.course_code}",
                    )
                )
                continue

        course_code = b.course_code or (todo.course_code if todo else None)

        # 撞课 / 撞已锁定的安排
        busy = busy_intervals_of(occs, b.date)
        if any(s < be and e > bs for bs, be in busy):
            result.rejected.append(
                RejectedBlock(b, "与已有安排（课程/睡眠/已保存的计划）重叠")
            )
            continue

        # 「不想学」的时段：硬排除（提示词里说过，代码仍需兜底）
        quiet = next(
            (q for q in quiet_windows_for(prefs, b.date) if s < q.end_min and e > q.start_min),
            None,
        )
        if quiet is not None:
            result.rejected.append(
                RejectedBlock(b, f"落在你说了不想学的时段（{quiet.label}），该时段不排学习")
            )
            continue

        # 必须是真正的空闲时段内
        free = free_slots(occs, b.date, prefs, min_minutes=opts.min_chunk)
        inside = any(s >= to_min(f.start) and e <= to_min(f.end) for f in free)
        if not inside:
            result.rejected.append(
                RejectedBlock(b, "落在不可用时段（不在有效学习时间内或总时长为空）")
            )
            continue

        # 同一天内块之间不重叠
        day_used = used_per_day.get(b.date, [])
        if any(s < be and e > bs for bs, be in day_used):
            result.rejected.append(RejectedBlock(b, "与同一天已接受的其他块重叠"))
            continue

        # 每日总量
        day_total = per_day.get(b.date, 0)
        if day_total + minutes > opts.per_day_minutes + tol:
            result.rejected.append(
                RejectedBlock(
                    b,
                    f"当天已排 {day_total} 分钟，再加 {minutes} 超过每日上限 {opts.per_day_minutes}",
                )
            )
            continue

        # 每周总量（与 TS 一致：按日期前缀近似分组）
        if opts.week_cap is not None:
            week_key = b.date[:8]
            used = week_used.get(week_key, 0)
            if used + minutes > opts.week_cap:
                result.rejected.append(
                    RejectedBlock(b, f"本周已排 {used} 分钟，超过每周上限 {opts.week_cap}")
                )
                continue
            week_used[week_key] = used + minutes

        day_used.append((s, e))
        used_per_day[b.date] = day_used
        per_day[b.date] = day_total + minutes
        result.accepted.append(
            AcceptedBlock(
                date=b.date,
                start=to_time(s),
                end=to_time(e),
                minutes=minutes,
                course_code=course_code,
                kind=b.kind,
                task=b.task,
                source_kind=infer_source_kind(b.task, b.source_ref, b.source_kind, resource_titles),
                source_ref=b.source_ref,
                reason=b.reason,
                todo_id=b.todo_id,
            )
        )
        if todo is not None:
            planned_by_todo[todo.id] = planned_by_todo.get(todo.id, 0) + minutes

    # 排进方案但总时长不够：不能说「完成了」，要让用户知道还差多少
    for t in todos:
        if t.due_date > opts.end:
            continue
        planned = planned_by_todo.get(t.id, 0)
        if planned < t.est_minutes:
            result.todo_shortfall.append(
                TodoShortfall(
                    todo_id=t.id,
                    title=t.title,
                    due_date=t.due_date,
                    planned=planned,
                    needed=t.est_minutes,
                )
            )
    return result
