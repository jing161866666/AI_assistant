"""科目注册表：科目先登记，教材库由 build:course 单独构建；AI 辅助由用户逐科勾选。"""

from __future__ import annotations

from dataclasses import dataclass

from .db import Store


@dataclass(slots=True)
class SubjectRow:
    course_code: str
    course_name: str
    textbook_file: str | None
    learner_file: str | None
    ai_enabled: bool
    active: bool


def _to_row(r) -> SubjectRow:
    return SubjectRow(
        course_code=r["course_code"],
        course_name=r["course_name"],
        textbook_file=r["textbook_file"],
        learner_file=r["learner_file"],
        ai_enabled=bool(r["ai_enabled"]),
        active=bool(r["active"]),
    )


def register_subject(
    store: Store,
    code: str,
    name: str,
    *,
    textbook_file: str | None = None,
    ai_enabled: bool | None = None,
    note: str | None = None,
) -> SubjectRow:
    key = code.strip().upper()
    if not key:
        raise ValueError("科目代码不能为空")
    if not name.strip():
        raise ValueError("科目名不能为空")
    store.x(
        """INSERT INTO subject (course_code, course_name, textbook_file, ai_enabled, note)
           VALUES (?,?,?,?,?)
           ON CONFLICT(course_code) DO UPDATE SET
             course_name = excluded.course_name,
             textbook_file = COALESCE(excluded.textbook_file, subject.textbook_file),
             ai_enabled = COALESCE(?, subject.ai_enabled),
             note = COALESCE(excluded.note, subject.note),
             updated_at = datetime('now')""",
        (key, name.strip(), textbook_file, 1 if ai_enabled is None or ai_enabled else 0, note, None if ai_enabled is None else (1 if ai_enabled else 0)),
    )
    store.event("subject_registered", ref_type="subject", payload={"code": key})
    return get_subject(store, key)  # type: ignore[return-value]


def get_subject(store: Store, code: str) -> SubjectRow | None:
    row = store.one("SELECT * FROM subject WHERE course_code = ?", (code.strip().upper(),))
    return _to_row(row) if row else None


def list_subjects(store: Store, *, include_inactive: bool = False) -> list[SubjectRow]:
    sql = "SELECT * FROM subject"
    if not include_inactive:
        sql += " WHERE active = 1"
    return [_to_row(r) for r in store.q(sql + " ORDER BY course_code")]


def subject_codes(store: Store, *, include_inactive: bool = False) -> list[str]:
    return [s.course_code for s in list_subjects(store, include_inactive=include_inactive)]


def set_ai_subjects(store: Store, codes: list[str]) -> list[str]:
    """整段覆盖「允许 AI 辅助」的科目。返回最终启用的代码（升序）。"""

    chosen = sorted({c.strip().upper() for c in codes if c.strip()})
    known = {s.course_code for s in list_subjects(store, include_inactive=True)}
    unknown = [c for c in chosen if c not in known]
    if unknown:
        raise ValueError(f"这些科目还没登记：{'、'.join(unknown)}")
    store.x("UPDATE subject SET ai_enabled = 0")
    for c in chosen:
        store.x(
            "UPDATE subject SET ai_enabled = 1, updated_at = datetime('now') WHERE course_code = ?",
            (c,),
        )
    store.event("ai_subjects_set", payload={"codes": chosen})
    return chosen


def is_ai_enabled(store: Store, code: str) -> bool:
    row = store.one("SELECT ai_enabled FROM subject WHERE course_code = ?", (code.strip().upper(),))
    return bool(row and row["ai_enabled"])


def set_active(store: Store, code: str, active: bool) -> None:
    store.x(
        "UPDATE subject SET active = ?, updated_at = datetime('now') WHERE course_code = ?",
        (1 if active else 0, code.strip().upper()),
    )
    store.event("subject_active_set", ref_type="subject", payload={"code": code, "active": active})
