"""错题本：题干、错因类型、重做记录。resolved 表示「重做对了」。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .db import Store


@dataclass(slots=True)
class MistakeRow:
    id: int
    course_code: str | None
    title: str | None
    error_type: str | None
    error_detail: str | None
    resolved: bool
    saved_at: str
    raw_text: str | None = None
    my_answer: str | None = None
    correct_answer: str | None = None
    kp_codes: list[str] | None = None


def _to_mistake(r) -> MistakeRow:
    try:
        kps = json.loads(r["kp_codes"]) if r["kp_codes"] else []
    except json.JSONDecodeError:
        kps = []
    return MistakeRow(
        id=int(r["id"]),
        course_code=r["course_code"],
        title=r["title"],
        error_type=r["error_type"],
        error_detail=r["error_detail"],
        resolved=bool(r["resolved"]),
        saved_at=r["saved_at"],
        raw_text=r["raw_text"],
        my_answer=r["my_answer"],
        correct_answer=r["correct_answer"],
        kp_codes=kps,
    )


def add_mistake(
    store: Store,
    *,
    course_code: str | None = None,
    title: str | None = None,
    raw_text: str | None = None,
    my_answer: str | None = None,
    correct_answer: str | None = None,
    error_type: str | None = None,
    error_detail: str | None = None,
    kp_codes: list[str] | None = None,
    source: str = "text",
) -> MistakeRow:
    mid = store.x(
        """INSERT INTO mistake
             (course_code, title, kp_codes, source, raw_text, my_answer,
              correct_answer, error_type, error_detail)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            (course_code or "").strip().upper() or None,
            title,
            json.dumps(kp_codes or [], ensure_ascii=False),
            source,
            raw_text,
            my_answer,
            correct_answer,
            error_type,
            error_detail,
        ),
    )
    store.event("mistake_added", ref_type="mistake", ref_id=mid, payload={"course": course_code})
    return get_mistake(store, mid)  # type: ignore[return-value]


def get_mistake(store: Store, mistake_id: int) -> MistakeRow | None:
    row = store.one("SELECT * FROM mistake WHERE id = ?", (mistake_id,))
    return _to_mistake(row) if row else None


def list_mistakes(
    store: Store, *, course: str | None = None, include_resolved: bool = True
) -> list[MistakeRow]:
    conds: list[str] = []
    args: list[Any] = []
    if course:
        conds.append("course_code = ?")
        args.append(course.strip().upper())
    if not include_resolved:
        conds.append("resolved = 0")
    sql = "SELECT * FROM mistake"
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    return [_to_mistake(r) for r in store.q(sql + " ORDER BY saved_at DESC, id DESC", args)]


def stats(store: Store, *, course: str | None = None) -> dict[str, int]:
    conds: list[str] = []
    args: list[Any] = []
    if course:
        conds.append("course_code = ?")
        args.append(course.strip().upper())
    base = "SELECT COUNT(*) AS c FROM mistake"
    total = int(store.one(base + (f" WHERE {' AND '.join(conds)}" if conds else ""), args)["c"])  # type: ignore[index]
    unresolved_conds = [*conds, "resolved = 0"]
    unresolved = int(
        store.one(base + " WHERE " + " AND ".join(unresolved_conds), args)["c"]  # type: ignore[index]
    )
    return {"total": total, "unresolved": unresolved}


def resolve(store: Store, mistake_id: int, resolved: bool = True) -> bool:
    cur = store.conn.execute(
        "UPDATE mistake SET resolved = ? WHERE id = ?", (1 if resolved else 0, mistake_id)
    )
    store.conn.commit()
    if cur.rowcount:
        store.event("mistake_resolved", ref_type="mistake", ref_id=mistake_id, payload={"resolved": resolved})
    return bool(cur.rowcount)


def delete(store: Store, mistake_id: int) -> bool:
    cur = store.conn.execute("DELETE FROM mistake WHERE id = ?", (mistake_id,))
    store.conn.commit()
    if cur.rowcount:
        store.event("mistake_deleted", ref_type="mistake", ref_id=mistake_id)
    return bool(cur.rowcount)


def add_attempt(
    store: Store, mistake_id: int, *, correct: bool, my_answer: str | None = None, note: str | None = None
) -> int:
    if get_mistake(store, mistake_id) is None:
        raise ValueError("错题不存在")
    # 重做历史、掌握状态及事件必须同时成功或回滚。
    with store.conn:
        cur = store.conn.execute(
            "INSERT INTO mistake_attempt (mistake_id, correct, my_answer, note) VALUES (?,?,?,?)",
            (mistake_id, int(correct), my_answer, note),
        )
        aid = int(cur.lastrowid)
        store.conn.execute("UPDATE mistake SET resolved=? WHERE id=?", (int(correct), mistake_id))
        store.conn.execute(
            "INSERT INTO event (type, ref_type, ref_id, payload) VALUES (?,?,?,?)",
            ("mistake_attempt", "mistake", mistake_id, json.dumps({"correct": correct, "attempt_id": aid})),
        )
    return aid
