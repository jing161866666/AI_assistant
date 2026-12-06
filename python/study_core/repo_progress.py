"""章节进度与章节名：按科目落在各自记忆库，跨科目不串库。"""

from __future__ import annotations

from .db import Store

STATUSES = ("not_started", "learning", "done")


def _conn(store: Store, course: str):
    return store.progress_db(course)


def set_chapter_progress(
    store: Store,
    course: str,
    chapter_no: int,
    status: str,
    *,
    title: str | None = None,
    source: str = "manual",
    evidence: str | None = None,
    confidence: float = 0.8,
) -> None:
    code = course.strip().upper()
    if status not in STATUSES:
        raise ValueError(f"章节状态只能是 {' / '.join(STATUSES)}")
    conn = _conn(store, code)
    # 同课程只允许一条 learning：置 learning 前先把别的 learning 降为 done
    if status == "learning":
        conn.execute(
            """UPDATE chapter_progress SET status='done', updated_at=datetime('now')
               WHERE course_code = ? AND status = 'learning' AND chapter_no <> ?""",
            (code, chapter_no),
        )
    conn.execute(
        """INSERT INTO chapter_progress
             (course_code, chapter_no, chapter_title, status, confidence, source, evidence, updated_at)
           VALUES (?,?,?,?,?,?,?, datetime('now'))
           ON CONFLICT(course_code, chapter_no) DO UPDATE SET
             chapter_title = COALESCE(excluded.chapter_title, chapter_progress.chapter_title),
             status = excluded.status,
             confidence = excluded.confidence,
             source = excluded.source,
             evidence = excluded.evidence,
             updated_at = datetime('now')""",
        (code, chapter_no, title, status, confidence, source, evidence),
    )
    conn.commit()


def advance_to(store: Store, course: str, chapter_no: int) -> None:
    """「学到第 N 章」= 前 N-1 章已学完，第 N 章正在学；N 之后回退为未开始。"""

    for n in range(1, chapter_no + 1):
        set_chapter_progress(
            store,
            course,
            n,
            "done" if n < chapter_no else "learning",
            source="manual",
            evidence=f"用户确认学到第 {chapter_no} 章",
            confidence=1.0,
        )
    conn = _conn(store, course)
    conn.execute(
        """UPDATE chapter_progress SET status='not_started', updated_at=datetime('now')
           WHERE course_code = ? AND chapter_no > ? AND status <> 'not_started'""",
        (course.strip().upper(), chapter_no),
    )
    conn.commit()
    store.event("progress_advanced", ref_type="chapter_progress", payload={"course": course, "chapter": chapter_no})


def list_chapter_progress(store: Store, course: str) -> list[dict]:
    code = course.strip().upper()
    rows = _conn(store, code).execute(
        "SELECT * FROM chapter_progress WHERE course_code = ? ORDER BY chapter_no", (code,)
    ).fetchall()
    return [dict(r) for r in rows]


def clear_chapter_progress(store: Store, course: str) -> int:
    code = course.strip().upper()
    conn = _conn(store, code)
    cur = conn.execute("DELETE FROM chapter_progress WHERE course_code = ?", (code,))
    conn.commit()
    n = int(cur.rowcount or 0)
    store.event("progress_cleared", ref_type="chapter_progress", payload={"course": code, "removed": n})
    return n


def learned_set(store: Store, course: str) -> set[int]:
    code = course.strip().upper()
    rows = _conn(store, code).execute(
        "SELECT chapter_no FROM chapter_progress WHERE course_code = ? AND status IN ('learning','done')",
        (code,),
    ).fetchall()
    return {int(r["chapter_no"]) for r in rows}


def max_learned(store: Store, course: str) -> int | None:
    nums = learned_set(store, course)
    return max(nums) if nums else None


# ───────── 章节名覆盖（只作用于本机，不改教材库） ─────────


def set_chapter_name(store: Store, course: str, chapter_no: int, title: str) -> None:
    if not title.strip():
        raise ValueError("章节名不能为空")
    conn = _conn(store, course)
    conn.execute(
        """INSERT INTO chapter_name (course_code, chapter_no, title, source, updated_at)
           VALUES (?,?,?,'user', datetime('now'))
           ON CONFLICT(course_code, chapter_no) DO UPDATE SET
             title = excluded.title, source = 'user', updated_at = datetime('now')""",
        (course.strip().upper(), chapter_no, title.strip()),
    )
    conn.commit()


def list_chapter_names(store: Store, course: str) -> dict[int, str]:
    code = course.strip().upper()
    rows = _conn(store, code).execute(
        "SELECT chapter_no, title FROM chapter_name WHERE course_code = ?", (code,)
    ).fetchall()
    return {int(r["chapter_no"]): r["title"] for r in rows}


def clear_chapter_name(store: Store, course: str, chapter_no: int) -> bool:
    conn = _conn(store, course)
    cur = conn.execute(
        "DELETE FROM chapter_name WHERE course_code = ? AND chapter_no = ?",
        (course.strip().upper(), chapter_no),
    )
    conn.commit()
    return bool(cur.rowcount)
