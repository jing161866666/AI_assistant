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


def split_budget(
    weights: Sequence[tuple[str, float]], total: int, min_chunk: int
) -> list[tuple[str, int]]:
    """按权重分预算，但保证每块 ≥ min_chunk（碎片并给前一块）。

    30 分钟均分给两门课会变成 18/12，两块都短于最小块，结果一块都排不进去。
    """

    if total < min_chunk:
        return []
    parts = split_minutes(weights, total)
    out: list[tuple[str, int]] = []
    carry = 0
    for code, m in parts:
        m += carry
        if m >= min_chunk:
            out.append((code, m))
            carry = 0
        else:
            carry = m
    if carry and out:
        code, m = out[0]
        out[0] = (code, m + carry)
    if not out and parts:
        out.append((parts[0][0], total))
    return out


# ───────────────────────── 每天排什么 ─────────────────────────

_PE_RE = re.compile(r"体育|体适能|体能训练")
_LAB_RE = re.compile(r"实验")


def is_pe_course(title: str) -> bool:
    """体育课不算进「每天上课 = 学习时间」的统计。"""

    return bool(_PE_RE.search(str(title or "")))


def is_lab_course(title: str) -> bool:
    """实验课：它的数据处理必须排在实验结束之后。"""

    return bool(_LAB_RE.search(str(title or "")))


def class_minutes_on(occs: Sequence[Occurrence], date: str) -> int:
    """当天上课分钟数（体育课除外）；上课也算学习时间，排自习要从预算里扣掉。"""

    total = 0
    for o in occs:
        if o.date != date or o.category != "academic" or is_pe_course(o.title):
            continue
        total += max(0, to_min(o.end) - to_min(o.start))
    return total


def ensure_subject_label(text: str, code: str | None, names: Mapping[str, str]) -> str:
    """标题必须点明学科，禁止只写「第 10 章 / 3.1-3.5 题」。"""

    t = str(text or "").strip()
    if not t or not code:
        return t
    upper = code.upper()
    name = names.get(upper, names.get(code, upper))
    if name in t or upper in t.upper():
        return t
    return f"{name}：{t}"


@dataclass(slots=True)
class StudyTask:
    course_code: str | None
    kind: str  # preview | review | practice | netcourse | study
    label: str
    minutes: int
    # 复习必须在课程结束之后；预习必须在课程开始之前（禁止反着排）
    earliest: int | None = None
    latest: int | None = None
    # 实验数据处理：放不下就记欠账，次日优先补
    lab: bool = False


def tasks_for_day(
    occs: Sequence[Occurrence],
    date: str,
    minutes: int,
    *,
    weights: Sequence[tuple[str, float]],
    names: Mapping[str, str] | None = None,
    netcourses: Iterable[str] = (),
    pending: Sequence[str] = (),
    pending_lab: Sequence[str] = (),
    allow: set[str] | None = None,
    min_chunk: int = 25,
) -> list[StudyTask]:
    """当天该排什么（顺序 = 放置优先级）：

    1) 昨天实验没排上的数据处理（欠账）
    2) 课前预习：必须在课程开始之前结束（**禁止课后预习**）
    3) 实验数据处理：必须在实验课结束之后
    4) 课后复习：必须在课程结束之后开始（**禁止课前复习**）
    5) 作业 / 网课：剩余预算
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

    def floor_chunk(n: int) -> int:
        return max(0, (n // min_chunk) * min_chunk)

    classes = [
        {
            "code": (o.course_code or "").upper(),
            "title": o.title,
            "start": to_min(o.start) if _HHMM_RE.fullmatch(o.start or "") else None,
            "end": to_min(o.end) if _HHMM_RE.fullmatch(o.end or "") else None,
            "lab": is_lab_course(o.title),
        }
        for o in occs
        if o.date == date and o.category == "academic"
    ]
    classes = [c for c in classes if c["code"] and in_allow(c["code"])]

    tasks: list[StudyTask] = []

    # 1) 欠账的实验数据处理：实验已经做完，今天任何空档都行
    # 实验数据处理是硬需求（不做完实验写不了报告），不受「投入占比 0 不排」限制
    lab_codes = sorted({c["code"] for c in classes if c["lab"]})
    lab_budget = (
        max(min_chunk, floor_chunk(minutes // 5)) if minutes >= 2 * min_chunk else floor_chunk(minutes // 5)
    )
    for code in pending_lab:
        c = code.upper()
        if not in_allow(c) or c in lab_codes:
            continue
        m = max(lab_budget, min_chunk)
        tasks.append(
            StudyTask(c, "practice", f"实验数据处理：{label(c)}", min(m, minutes), lab=True)
        )

    # 2) 课前预习：必须在课程开始之前结束（禁止课后预习）
    preview_budget = (
        max(min_chunk, floor_chunk(minutes // 4))
        if minutes >= 2 * min_chunk
        else floor_chunk(minutes // 4)
    )
    preview_codes = [
        c for c in dict.fromkeys(x["code"] for x in classes) if weight_of.get(c, 1.0) > 0
    ]
    timed = [c for c in classes if c["start"] is not None]
    if preview_budget >= min_chunk and preview_codes and timed:
        weighted = [(c, weight_of.get(c, 1.0)) for c in preview_codes]
        for c, m in split_budget(weighted, preview_budget, min_chunk):
            cls_list = sorted((x for x in timed if x["code"] == c), key=lambda x: x["start"])
            if not cls_list:
                continue
            tasks.append(
                StudyTask(
                    c, "preview", f"课前预习：{label(c)}", m, latest=cls_list[0]["start"]
                )
            )

    # 3) 当天的实验数据处理：必须等实验课结束之后
    lab_classes = [c for c in classes if c["lab"] and c["end"] is not None]
    if lab_classes and lab_budget >= min_chunk:
        codes = list(dict.fromkeys(c["code"] for c in lab_classes))
        for c, m in split_budget([(x, 1.0) for x in codes], lab_budget, min_chunk):
            ends = [x["end"] for x in lab_classes if x["code"] == c]
            if not ends:
                continue
            tasks.append(
                StudyTask(
                    c,
                    "practice",
                    f"实验数据处理：{label(c)}",
                    m,
                    earliest=max(ends),
                    lab=True,
                )
            )

    # 4) 课后复习：必须在课程结束之后开始（禁止课前复习）；欠账复习当天无这门课时不限
    review_codes: list[str] = []
    for c in classes:
        if c["code"] not in review_codes:
            review_codes.append(c["code"])
    for c in pending:
        code = c.upper()
        if in_allow(code) and code not in review_codes:
            review_codes.append(code)
    review_budget = floor_chunk(minutes // 2)
    if review_codes and review_budget >= min_chunk:
        weighted = [(c, weight_of.get(c, 1.0)) for c in review_codes if weight_of.get(c, 1.0) > 0]
        if weighted:
            for c, m in split_budget(weighted, review_budget, min_chunk):
                ends = [x["end"] for x in classes if x["code"] == c and x["end"] is not None]
                tasks.append(
                    StudyTask(
                        c,
                        "review",
                        f"温习课上内容：{label(c)}",
                        m,
                        earliest=max(ends) if ends else None,
                    )
                )

    # 5) 剩余预算给作业 / 网课
    used = sum(t.minutes for t in tasks)
    rest = max(0, minutes - used)
    if rest >= min_chunk:
        parts = [(c, w) for c, w in weights if w > 0 and in_allow(c)]
        if not parts:
            tasks.append(StudyTask(None, "study", "自主学习（未设置科目投入占比）", rest))
        else:
            for c, m in split_budget(parts, rest, min_chunk):
                is_net = c.upper() in net
                tasks.append(
                    StudyTask(
                        c,
                        "netcourse" if is_net else "practice",
                        f"看网课 + 做配套练习：{label(c)}"
                        if is_net
                        else f"做作业 / 刷题：{label(c)}",
                        m,
                    )
                )
    return tasks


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


def pick_task(tasks: Sequence[StudyTask], cursor: int, seg_end: int, min_chunk: int) -> int:
    """在 [cursor, seg_end] 里挑第一个放得下的任务。

    预习的 latest（必须课前）和复习的 earliest（必须课后）都在这里判，
    所以「课前复习 / 课后预习」这种排法在规则版里不可能出现。
    """

    for i, t in enumerate(tasks):
        if t.minutes < min_chunk:
            continue
        s0 = max(cursor, t.earliest or 0)
        e0 = min(seg_end, t.latest if t.latest is not None else 24 * 60)
        if e0 - s0 >= min_chunk:
            return i
    return -1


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
    # 实验数据处理欠账：实验课当天没排上（比如实验结束太晚），第二天补
    pending_lab: set[str] = set()

    d = start
    while parse_date(d) <= parse_date(end):
        if not study_allowed_events(term.events, d):
            d = add_days(d, 1)
            continue
        wk = resolve_week(d, term.start_date)
        used_week = week_used.get(wk, 0)
        # 每天上课时间也算学习时间（体育课除外）：先把上课分钟从每日预算里扣掉
        remaining = per_day_minutes - class_minutes_on(occs, d)
        if week_cap is not None:
            remaining = min(remaining, week_cap - used_week)
        if remaining <= 0:
            # 上课已把预算占满，但当天的实验数据处理不能漏：记欠账，第二天补
            for o in occs:
                if o.date != d or o.category != "academic" or not is_lab_course(o.title):
                    continue
                code = (o.course_code or "").upper()
                if not code:
                    continue
                if allow is not None and code not in allow:
                    continue
                pending_lab.add(code)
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
                pending_lab=sorted(pending_lab),
                allow=allow,
                min_chunk=min_chunk,
            )
        else:
            tasks = [StudyTask(None, "study", "", remaining)]
        if not tasks:
            d = add_days(d, 1)
            continue

        placed = 0
        for slot in slots:
            segs = slot_segments(to_min(slot.start), to_min(slot.end), windows, min_chunk)
            for seg_s, seg_e, _pref in segs:
                cursor = seg_s
                # 预习只能在课前、复习只能在课后，所以每排一块都要重新挑能放进当前位置的任务
                while cursor + min_chunk <= seg_e:
                    idx = pick_task(tasks, cursor, seg_e, min_chunk)
                    if idx < 0:
                        break
                    task = tasks[idx]
                    cursor = max(cursor, task.earliest or 0)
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
                if all(t.minutes < min_chunk for t in tasks):
                    break
            week_used[wk] = used_week + placed
            if all(t.minutes < min_chunk for t in tasks):
                break

        # 没排完的复习 / 实验数据处理记成欠账，第二天优先补
        for t in tasks:
            if not t.course_code:
                continue
            code = t.course_code.upper()
            if t.kind == "review":
                if t.minutes >= min_chunk:
                    pending_review.add(code)
                else:
                    pending_review.discard(code)
            elif t.lab:
                if t.minutes >= min_chunk:
                    pending_lab.add(code)
                else:
                    pending_lab.discard(code)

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
    # 每天上课分钟数（体育除外）：上课也算学习时间，要计入每日上限
    class_min: dict[str, int] = {}
    for o in occs:
        if o.category != "academic" or is_pe_course(o.title):
            continue
        class_min[o.date] = class_min.get(o.date, 0) + max(0, to_min(o.end) - to_min(o.start))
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

        # 当天这门课的节次（预习/复习/实验的时机都以它为准）
        code_upper = (course_code or "").upper()
        same_course_today = [
            o
            for o in occs
            if o.date == b.date
            and o.category == "academic"
            and (o.course_code or "").upper() == code_upper
        ]

        # 预习只能课前、复习只能课后（禁止课前复习、禁止课后预习）
        if b.kind == "preview" and course_code:
            if not same_course_today:
                result.rejected.append(
                    RejectedBlock(b, "预习要排在当天这门课之前，但这一天没有这门课")
                )
                continue
            first = min(to_min(o.start) for o in same_course_today)
            if e > first:
                result.rejected.append(
                    RejectedBlock(
                        b,
                        f"预习必须在「{same_course_today[0].title}」开始（{to_time(first)}）之前结束，"
                        f"这块到 {b.end}",
                    )
                )
                continue
        if b.kind == "review" and course_code and same_course_today:
            last = max(to_min(o.end) for o in same_course_today)
            if s < last:
                result.rejected.append(
                    RejectedBlock(
                        b,
                        f"复习必须等「{same_course_today[0].title}」结束（{to_time(last)}）之后开始；"
                        "课前复习不允许",
                    )
                )
                continue

        # 实验数据处理：必须做完实验之后（Todo 块有自己的截止日，不在这里判）
        if todo is None and "实验" in b.task and re.search(r"数据|处理|报告|结果|误差", b.task):
            labs = [
                o
                for o in occs
                if o.category == "academic"
                and is_lab_course(o.title)
                and (not code_upper or (o.course_code or "").upper() == code_upper)
                and o.date <= b.date
            ]
            if not labs:
                result.rejected.append(
                    RejectedBlock(b, "排期区间里没有实验课，不能排实验数据处理")
                )
                continue
            last_lab = max(labs, key=lambda o: (o.date, to_min(o.end)))
            if b.date == last_lab.date and s < to_min(last_lab.end):
                result.rejected.append(
                    RejectedBlock(
                        b,
                        f"实验数据处理必须等「{last_lab.title}」结束（{last_lab.end}）之后，"
                        f"这块 {b.start} 就开始了",
                    )
                )
                continue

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

        # 每日总量：上课时间也计入（体育课除外）
        day_total = per_day.get(b.date, 0)
        class_minutes = class_min.get(b.date, 0)
        if class_minutes + day_total + minutes > opts.per_day_minutes + tol:
            result.rejected.append(
                RejectedBlock(
                    b,
                    f"当天上课 {class_minutes} 分钟 + 已排 {day_total} 分钟，再加 {minutes} "
                    f"超过每日上限 {opts.per_day_minutes}（上课时间也计入学习时长，体育课除外）",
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


# ───────────────────────── 模型没排满时补齐 ─────────────────────────


def _gap_segments(busy: Sequence[tuple[int, int]], min_chunk: int) -> list[tuple[int, int]]:
    """把 busy 区间取补集：返回 [0,1440) 里长度 ≥ min_chunk 的空闲段。"""

    merged = sorted(busy)
    out: list[tuple[int, int]] = []
    cursor = 0
    for s, e in merged:
        if s - cursor >= min_chunk:
            out.append((cursor, s))
        cursor = max(cursor, e)
    if 24 * 60 - cursor >= min_chunk:
        out.append((cursor, 24 * 60))
    return out


def fill_plan_gaps(
    accepted: Sequence[AcceptedBlock],
    *,
    start: str,
    end: str,
    per_day_minutes: int,
    min_chunk: int,
    max_chunk: int,
    break_minutes: int = 5,
    occs: Sequence[Occurrence],
    prefs: Sequence[Preference] = (),
    weights: Sequence[tuple[str, float]] = (),
    names: Mapping[str, str] | None = None,
    netcourses: Iterable[str] = (),
    allow: set[str] | None = None,
) -> list[AcceptedBlock]:
    """模型常只排一两块就停（per_day=360 却只给 120）。

    用规则版的任务生成逻辑，把「per_day − 上课 − 已排」的缺口补进剩余空档；
    reason 标明「模型没排满，自动补齐」。允许与目标相差 ±60 分钟。
    """

    tol = 60
    names = names or {}
    out: list[AcceptedBlock] = []
    d = start
    while d <= end:
        day_blocks = [a for a in accepted if a.date == d]
        placed = sum(a.minutes for a in day_blocks)
        remaining = per_day_minutes - class_minutes_on(occs, d) - placed
        need = remaining - tol
        if need < min_chunk:
            d = add_days(d, 1)
            continue
        quiet = quiet_windows_for(prefs, d)
        busy: list[tuple[int, int]] = list(busy_intervals_of(occs, d))
        busy += [(to_min(a.start), to_min(a.end)) for a in day_blocks]
        busy += [(q.start_min, q.end_min) for q in quiet]
        tasks = tasks_for_day(
            occs,
            d,
            remaining,
            weights=weights,
            names=names,
            netcourses=netcourses,
            allow=allow,
            min_chunk=min_chunk,
        )
        if not tasks:
            d = add_days(d, 1)
            continue
        left = need
        for gs, ge in _gap_segments(busy, min_chunk):
            cursor = gs
            while left >= min_chunk and cursor + min_chunk <= ge:
                idx = pick_task(tasks, cursor, ge, min_chunk)
                if idx < 0:
                    break
                task = tasks[idx]
                cursor = max(cursor, task.earliest or 0)
                room = min(ge - cursor, max_chunk, task.minutes, left)
                if room < min_chunk:
                    break
                out.append(
                    AcceptedBlock(
                        date=d,
                        start=to_time(cursor),
                        end=to_time(cursor + room),
                        minutes=room,
                        course_code=task.course_code,
                        kind=task.kind,
                        task=task.label,
                        source_kind="none",
                        source_ref="",
                        reason="模型没排满，自动补齐",
                        todo_id=None,
                    )
                )
                task.minutes -= room
                left -= room
                cursor += room + break_minutes
            if left < min_chunk:
                break
        d = add_days(d, 1)
    return out


def plan_todos(*, todos, occs, prefs, start, end, today, per_day_minutes, max_chunk, break_minutes=0, now_minutes=0):
    """截止日优先的确定性 Todo 排期；所有建议仍经统一硬约束校验。"""
    proposal = []
    occupied = {}
    used = {}
    for todo in sorted(todos, key=lambda t: (t.due_date, t.id)):
        remaining = todo.est_minutes
        window = prefer_window_range(todo.prefer_window) or (0, 24 * 60)
        day = max(start, today)
        while day <= end and day < todo.due_date and remaining > 0:
            budget = max(0, per_day_minutes - class_minutes_on(occs, day) - used.get(day, 0))
            for slot in free_slots(occs, day, prefs, min_minutes=5):
                if slot.penalty or budget < 5:
                    continue
                segments = [(max(to_min(slot.start), window[0]), min(to_min(slot.end), window[1]))]
                for left, right in sorted(occupied.get(day, [])):
                    segments = [(a, b) for lo, hi in segments
                                for a, b in ((lo, min(hi, left)), (max(lo, right), hi)) if b > a]
                for lo, hi in segments:
                    cursor = max(lo, now_minutes) if day == today else lo
                    while remaining >= 5 and budget >= 5 and hi - cursor >= 5:
                        length = min(remaining, budget, max_chunk, hi - cursor)
                        # 不留下无法成块的 1–4 分钟尾数。
                        if 0 < remaining - length < 5 and length >= 10:
                            length -= 5 - (remaining - length)
                        if length < 5:
                            break
                        proposal.append(ProposedBlock(date=day, start=to_time(cursor), end=to_time(cursor + length),
                            task=todo.title, course_code=todo.course_code, kind="practice", todo_id=todo.id))
                        occupied.setdefault(day, []).append((cursor, cursor + length + break_minutes))
                        remaining -= length
                        budget -= length
                        used[day] = used.get(day, 0) + length
                        cursor += length + break_minutes
            day = add_days(day, 1)
    result = validate_proposal(proposal, opts=ProposalOptions(start=start, end=end,
        per_day_minutes=per_day_minutes, min_chunk=5, max_chunk=max_chunk, tolerance=0),
        occs=occs, todos=todos, prefs=prefs)
    # 所有未排满任务都如实报告，包括截止日在当前区间之后的任务。
    planned = {}
    for block in result.accepted:
        planned[block.todo_id] = planned.get(block.todo_id, 0) + block.minutes
    result.todo_shortfall = [TodoShortfall(t.id, t.title, t.due_date, planned.get(t.id, 0), t.est_minutes)
                            for t in todos if planned.get(t.id, 0) < t.est_minutes]
    return result
