"""章节进度与越界判定：对应 TS 版 `src/rag/progress-guard.ts` 与 `src/memory/chapter-progress.ts`。

分两层：
- 纯函数（本文件）：已学集合、最大已学章、越界项分类；
- 联网判定（未移植）：调用模型判断「解法用到了哪一章」，属于第 3 阶段。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .models import ChapterStatus

GUARD_STATUSES = ("ok", "no-progress", "no-outline", "failed")


@dataclass(slots=True)
class ChapterOutlineItem:
    """教材真实章节表里的一章。章节归属是先验知识，必须由教材给出。"""

    chapter_no: int
    title: str = ""


@dataclass(slots=True)
class BeyondItem:
    topic: str
    chapter_no: int | None
    why: str = ""


@dataclass(slots=True)
class ChapterRow:
    """`chapter_progress` 表里的一行。"""

    chapter_no: int
    status: ChapterStatus
    course_code: str | None = None
    chapter_title: str | None = None


@dataclass(slots=True)
class GuardOutcome:
    beyond: list[BeyondItem]
    uncertain: list[BeyondItem]
    all_within: bool


def learned_chapters(rows: Iterable[ChapterRow]) -> set[int]:
    """已学 = learning + done。跳过没学的章节同样算未学（集合，不是上限）。"""

    return {r.chapter_no for r in rows if r.status in ("learning", "done")}


def max_learned_chapter(rows: Iterable[ChapterRow]) -> int | None:
    """已学章节的最大编号；None 表示尚未设置进度。"""

    nums = [r.chapter_no for r in rows if r.status in ("learning", "done")]
    return max(nums) if nums else None


def classify_beyond(
    items: Sequence[BeyondItem],
    model_all_within: bool,
    learned: set[int],
    outline: Sequence[ChapterOutlineItem],
) -> GuardOutcome:
    """过滤 + 分类（纯函数，不调模型）：

    1) 章节号在表里、且不在已学集合 → beyond（确定越界）
    2) 章节号定位不到（None / 表外）→ uncertain（存疑，只在模型整体判定「有越界」时才提示）
    3) 章节号在已学集合 → 丢弃（学过的不算越界，哪怕学生是跳着学的）
    4) 模型说 all_within=true 时，存疑项不进 uncertain：尊重模型的整体结论，避免过度报警
    """

    valid = {o.chapter_no for o in outline}
    beyond: list[BeyondItem] = []
    unlocated: list[BeyondItem] = []

    for b in items:
        topic = (b.topic or "").strip()
        if not topic:
            continue
        if b.chapter_no is not None and b.chapter_no in valid:
            if b.chapter_no not in learned:
                beyond.append(BeyondItem(topic=topic, chapter_no=b.chapter_no, why=b.why))
        else:
            unlocated.append(BeyondItem(topic=topic, chapter_no=None, why=b.why))

    # 模型明确说「不是全部在范围内」，却一条都定位不到：不能静默判为无越界
    uncertain = [] if model_all_within else unlocated
    return GuardOutcome(
        beyond=beyond,
        uncertain=uncertain,
        all_within=not beyond and not uncertain,
    )


def classify_with_status(
    items: Sequence[BeyondItem],
    model_all_within: bool,
    learned: set[int] | None,
    outline: Sequence[ChapterOutlineItem],
) -> tuple[GuardOutcome, str]:
    """带 guard 状态的版本：没设进度 / 没章节表时不下判断，但要让调用方知道。"""

    if not learned:
        return GuardOutcome([], [], True), "no-progress"
    if not outline:
        return GuardOutcome([], [], True), "no-outline"
    return classify_beyond(items, model_all_within, learned, outline), "ok"


def format_chapters(nums: Iterable[int]) -> str:
    """把章节号排成「第1章、第2章」；空集合给出（空）。"""

    ordered = sorted(nums)
    if not ordered:
        return "（空）"
    return "、".join(f"第{n}章" for n in ordered)
