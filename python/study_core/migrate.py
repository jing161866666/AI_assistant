"""旧库迁移：把共享 learner.db 里某一科的习惯/章节进度搬进该科目的独立记忆库。

对应 TS 的 `migrateSubjectMemory` / `migrateAllSubjectMemory`：
- 迁移是幂等的：科目库写 `subject_meta.migrated_from_shared` 标记，迁过就跳过；
- 先复制、后删除共享库里的旧行（TS 会先 VACUUM INTO 备份整个库，这里由调用方负责备份）。
"""

from __future__ import annotations

import json

from .db import Store


def _marker(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM subject_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def migrate_subject_memory(store: Store, code: str) -> dict[str, int | bool]:
    """返回 {migrated, habits, evidence, chapters}；重复调用返回 migrated=False。"""

    normalized = code.strip().upper()
    sconn = store.subject_db(normalized)
    if _marker(sconn, "migrated_from_shared"):
        return {"migrated": False, "habits": 0, "evidence": 0, "chapters": 0}

    habits = store.q("SELECT * FROM habit WHERE course_code = ?", (normalized,))
    chapters = store.q("SELECT * FROM chapter_progress WHERE course_code = ?", (normalized,))

    n_habits = n_evidence = 0
    for h in habits:
        existing = sconn.execute(
            """SELECT id FROM habit WHERE dimension=? AND key=?
                 AND COALESCE(course_code,'') = COALESCE(?,'')
                 AND COALESCE(context,'') = COALESCE(?,'')""",
            (h["dimension"], h["key"], h["course_code"], h["context"]),
        ).fetchone()
        if existing:
            hid = int(existing["id"])
        else:
            cur = sconn.execute(
                """INSERT INTO habit
                     (dimension, key, value, course_code, context, confidence,
                      evidence_count, status, source, first_seen_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    h["dimension"],
                    h["key"],
                    h["value"],
                    h["course_code"],
                    h["context"],
                    h["confidence"],
                    h["evidence_count"],
                    h["status"],
                    h["source"],
                    h["first_seen_at"],
                    h["updated_at"],
                ),
            )
            hid = int(cur.lastrowid)
            n_habits += 1
        for ev in store.q("SELECT * FROM habit_evidence WHERE habit_id = ?", (h["id"],)):
            sconn.execute(
                """INSERT INTO habit_evidence (habit_id, source_type, source_id, snippet, weight, created_at)
                   VALUES (?,?,?,?,?,?)""",
                (hid, ev["source_type"], ev["source_id"], ev["snippet"], ev["weight"], ev["created_at"]),
            )
            n_evidence += 1

    n_chapters = 0
    for c in chapters:
        sconn.execute(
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
            (
                c["course_code"],
                c["chapter_no"],
                c["chapter_title"],
                c["status"],
                c["confidence"],
                c["source"],
                c["evidence"],
            ),
        )
        n_chapters += 1
    sconn.commit()

    # 共享库里的旧行清掉（已复制到科目库），避免画像里出现两份
    store.x("DELETE FROM habit_evidence WHERE habit_id IN (SELECT id FROM habit WHERE course_code = ?)", (normalized,))
    store.x("DELETE FROM habit WHERE course_code = ?", (normalized,))
    store.x("DELETE FROM chapter_progress WHERE course_code = ?", (normalized,))

    sconn.execute(
        "INSERT INTO subject_meta (key, value) VALUES ('migrated_from_shared', ?)",
        (json.dumps({"habits": n_habits, "evidence": n_evidence, "chapters": n_chapters}, ensure_ascii=False),),
    )
    sconn.commit()
    store.event(
        "subject_memory_migrated",
        ref_type="subject",
        payload={"course": normalized, "habits": n_habits, "evidence": n_evidence, "chapters": n_chapters},
    )
    return {"migrated": True, "habits": n_habits, "evidence": n_evidence, "chapters": n_chapters}


def migrate_all(store: Store) -> dict[str, int | list[str]]:
    codes = [r["course_code"] for r in store.q("SELECT course_code FROM subject ORDER BY course_code")]
    total = {"subjects": 0, "habits": 0, "evidence": 0, "chapters": 0}
    skipped: list[str] = []
    for code in codes:
        r = migrate_subject_memory(store, code)
        if not r["migrated"]:
            skipped.append(code)
            continue
        total["subjects"] += 1
        total["habits"] += int(r["habits"])
        total["evidence"] += int(r["evidence"])
        total["chapters"] += int(r["chapters"])
    return {**total, "skipped": skipped}
