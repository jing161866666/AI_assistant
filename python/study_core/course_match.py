"""课名匹配：课表课程名 → 教材库（科目代码）。

对应 TS 的 `src/memory/course-match.ts`，四段匹配：
1. 归一化精确 / 包含（字符可验，直接用）
2. 已确认别名（course_alias 表，用户点过确认）
3. 简称逐字校验（「大物下」→「大学物理下」，可字符串断言）
4. 模型兜底（在候选教材库里挑，`needs_confirm=true`，必须用户确认）

写库规则：前三段直接 confirmed；模型猜的写 pending；用户确认后覆盖为 confirmed。
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

MODEL_MATCH_SYSTEM = """你在把大学课表里的课程名，配到已有的教材库上。只输出 JSON。

规则：
1. 只能从给出的 code 里选，不许发明新的 code。
2. 一门课配一本库：同一门课不同学分/不同册（如「大学物理(B)II」与「大学物理实验(理工)II」）必须分开，
   宁可 code 为 null 也不要合并。
3. 配不上就给 null，不要硬凑。confidence 用 0-1 表示你的把握。
4. reason 一句话，20 字内。

输出格式：{"matches":[{"course":"课表原名","code":"PHY2 或 null","confidence":0.9,"reason":"..."}]}"""

ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6"}
_ROMAN_RE = re.compile(r"(?<![a-z0-9])(iii|ii|iv|vi|i|v)$")
_BRACKETS = str.maketrans({"（": "(", "【": "(", "[": "(", "〔": "(", "）": ")", "】": ")", "]": ")", "〕": ")"})
_SEP_RE = re.compile(r"[\s·・,，、_\-—–]")


def normalize_course_name(raw: str) -> str:
    """全角转半角、大小写统一、括号统一、去分隔符、结尾罗马数字转阿拉伯。"""

    s = unicodedata.normalize("NFKC", str(raw or "")).lower()
    s = s.translate(_BRACKETS)
    s = _SEP_RE.sub("", s)
    s = _ROMAN_RE.sub(lambda m: ROMAN.get(m.group(1), m.group(1)), s)
    return s


def containment(a: str, b: str) -> bool:
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) < 5:
        return False
    if short not in long:
        return False
    return len(long) - len(short) <= 8


def short_name_score(official_name: str, folder_name: str) -> float:
    """官方名里能否按顺序逐字找到简称；0 = 不可验，0.9 = 可验。"""

    off = re.sub(r"[^0-9a-z\u4e00-\u9fa5]", "", normalize_course_name(official_name))
    short = re.sub(r"[^0-9a-z\u4e00-\u9fa5]", "", normalize_course_name(folder_name))
    if len(short) < 2 or len(off) < len(short):
        return 0.0
    i = 0
    for ch in off:
        if ch == short[i]:
            i += 1
        if i == len(short):
            return 0.9
    return 0.0


def best_short_name_score(a: str, b: str) -> float:
    return max(short_name_score(a, b), short_name_score(b, a))


@dataclass(slots=True)
class LibraryRef:
    code: str
    name: str
    file: str
    chapters: int
    chapter_nos: int
    chunks: int


def read_library(textbook_dir: Path, file: str) -> LibraryRef | None:
    path = Path(textbook_dir) / file
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT code, name FROM course LIMIT 1").fetchone()
            chapters = int(conn.execute("SELECT COUNT(*) c FROM chapter").fetchone()["c"])
            chapter_nos = int(
                conn.execute("SELECT COUNT(*) c FROM chapter WHERE chapter_no IS NOT NULL").fetchone()["c"]
            )
            chunks = int(conn.execute("SELECT COUNT(*) c FROM chunk").fetchone()["c"])
            code = (row["code"] if row else file.removeprefix("course-").removesuffix(".db")).upper()
            name = (row["name"] if row else code) or file
            return LibraryRef(code=code, name=name, file=file, chapters=chapters, chapter_nos=chapter_nos, chunks=chunks)
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def list_libraries(textbook_dir: Path) -> list[LibraryRef]:
    if not Path(textbook_dir).exists():
        return []
    out = []
    for path in sorted(Path(textbook_dir).glob("*.db")):
        lib = read_library(textbook_dir, path.name)
        if lib:
            out.append(lib)
    return out


def load_timetable_courses(store) -> list[str]:
    rows = store.q(
        """SELECT DISTINCT title FROM schedule
           WHERE category = 'academic' AND title IS NOT NULL AND title <> ''
           ORDER BY title"""
    )
    return [r["title"] for r in rows]


def load_aliases(store) -> list[dict]:
    return [
        {"alias": r["alias"], "course_code": r["course_code"], "source": r["source"], "status": r["status"]}
        for r in store.q("SELECT alias, course_code, source, status FROM course_alias")
    ]


def save_match_result(
    store, *, name: str, code: str | None, tier: str, confidence: float, reason: str, needs_confirm: bool
) -> None:
    if not code:
        return
    if tier in ("exact", "alias") or (tier == "short" and not needs_confirm):
        store.x(
            """INSERT INTO course_alias (alias, course_code, source, status, confidence, reason, updated_at)
               VALUES (?,?,?,?,?,?, datetime('now'))
               ON CONFLICT(alias, course_code) DO UPDATE SET
                 source=excluded.source, status=excluded.status,
                 confidence=excluded.confidence, reason=excluded.reason,
                 updated_at=datetime('now')""",
            (name, code, tier, "confirmed", confidence, reason),
        )
    else:
        store.x(
            """INSERT INTO course_alias (alias, course_code, source, status, confidence, reason, updated_at)
               VALUES (?,?,?,?,?,?, datetime('now'))
               ON CONFLICT(alias, course_code) DO UPDATE SET
                 source=excluded.source,
                 status=CASE WHEN course_alias.status='confirmed' THEN 'confirmed' ELSE 'pending' END,
                 confidence=excluded.confidence, reason=excluded.reason,
                 updated_at=datetime('now')""",
            (name, code, "model", "pending", confidence, reason),
        )


def confirm_alias(store, alias: str, code: str, accepted: bool) -> None:
    key = code.strip().upper()
    if accepted:
        store.x(
            """INSERT INTO course_alias (alias, course_code, source, status, confidence, reason, updated_at)
               VALUES (?,?,'user','confirmed',1,'用户确认', datetime('now'))
               ON CONFLICT(alias, course_code) DO UPDATE SET
                 source='user', status='confirmed', confidence=1, reason='用户确认',
                 updated_at=datetime('now')""",
            (alias, key),
        )
    else:
        store.x(
            """UPDATE course_alias SET status='rejected', source='user', updated_at=datetime('now')
               WHERE alias=? AND course_code=?""",
            (alias, key),
        )


def default_matcher(client, courses: Sequence[str], libraries: Sequence[LibraryRef]) -> list[dict]:
    """模型兜底：只让它从候选 code 里挑，不认识的给 null。"""

    if not courses or not libraries:
        return []
    raw = client.chat(
        "extract",
        [
            {"role": "system", "content": MODEL_MATCH_SYSTEM},
            {
                "role": "user",
                "content": "\n\n".join(
                    [
                        "【候选教材库】\n" + "\n".join(f"{lib.code} = {lib.name}" for lib in libraries),
                        "【待匹配课程】\n" + "\n".join(courses),
                    ]
                ),
            },
        ],
        max_tokens=1200,
        temperature=0,
        json_mode=True,
    )
    try:
        data = json.loads(raw)
        items = data.get("matches") if isinstance(data, dict) else []
    except json.JSONDecodeError:
        return []
    out = []
    for m in items if isinstance(items, list) else []:
        if not isinstance(m, dict):
            continue
        try:
            conf = float(m.get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0.0
        out.append(
            {
                "course": str(m.get("course") or ""),
                "code": str(m["code"]).upper() if m.get("code") else None,
                "confidence": max(0.0, min(1.0, conf)),
                "reason": str(m.get("reason") or ""),
            }
        )
    return out


def match_courses(
    store,
    textbook_dir: Path,
    *,
    courses: Sequence[str] | None = None,
    use_model: bool = True,
    matcher: Callable[[Sequence[str], Sequence[LibraryRef]], list[dict]] | None = None,
    libraries: Sequence[LibraryRef] | None = None,
) -> dict[str, Any]:
    libs = list(libraries) if libraries is not None else list_libraries(textbook_dir)
    names = list(courses) if courses is not None else load_timetable_courses(store)
    aliases = load_aliases(store)
    by_code = {lib.code.lower(): lib for lib in libs}

    results: list[dict] = []
    unresolved: list[str] = []

    for name in names:
        norm = normalize_course_name(name)

        hit = next((lib for lib in libs if normalize_course_name(lib.name) == norm), None)
        if hit is None:
            hit = next((lib for lib in libs if containment(norm, normalize_course_name(lib.name))), None)
        if hit is not None:
            results.append(
                {
                    "name": name,
                    "code": hit.code,
                    "library": hit,
                    "tier": "exact",
                    "confidence": 1.0 if normalize_course_name(hit.name) == norm else 0.85,
                    "reason": "课名归一化后与教材库自报名称一致",
                    "needs_confirm": False,
                }
            )
            continue

        alias = next(
            (
                a
                for a in aliases
                if a["alias"] == name and a["status"] == "confirmed" and a["course_code"].lower() in by_code
            ),
            None,
        )
        if alias:
            lib = by_code.get(alias["course_code"].lower())
            results.append(
                {
                    "name": name,
                    "code": lib.code if lib else None,
                    "library": lib,
                    "tier": "alias",
                    "confidence": 1.0,
                    "reason": f"别名表已确认（来源 {alias['source']}）",
                    "needs_confirm": False,
                }
            )
            continue

        short_hits = sorted(
            ((lib, best_short_name_score(lib.name, name)) for lib in libs),
            key=lambda x: x[1],
            reverse=True,
        )
        short_hits = [(lib, score) for lib, score in short_hits if score > 0]
        if short_hits:
            best_lib, best_score = short_hits[0]
            ambiguous = len(short_hits) > 1 and short_hits[1][1] == best_score
            results.append(
                {
                    "name": name,
                    "code": best_lib.code,
                    "library": best_lib,
                    "tier": "short",
                    "confidence": 0.5 if ambiguous else best_score,
                    "reason": (
                        f"简称同时符合多个库（{' / '.join(lib.name for lib, _ in short_hits)}），请选一个"
                        if ambiguous
                        else "简称逐字对得上官方课名（可字符串校验）"
                    ),
                    "needs_confirm": ambiguous,
                }
            )
            continue

        unresolved.append(name)

    if use_model and unresolved and libs:
        guess_fn = matcher or (lambda cs, ls: default_matcher(_MODEL_CLIENT[0], cs, ls))
        try:
            guesses = guess_fn(unresolved, libs)
        except Exception:
            guesses = []
        for name in unresolved:
            g = next((x for x in guesses if x.get("course") == name), None)
            lib = by_code.get((g or {}).get("code", "").lower()) if g and g.get("code") else None
            results.append(
                {
                    "name": name,
                    "code": lib.code if lib else None,
                    "library": lib,
                    "tier": "model" if lib else "none",
                    "confidence": float(g.get("confidence") or 0) if g else 0.0,
                    "reason": (g or {}).get("reason") or "模型也没把握",
                    "needs_confirm": bool(lib),
                }
            )
    else:
        for name in unresolved:
            results.append(
                {
                    "name": name,
                    "code": None,
                    "library": None,
                    "tier": "none",
                    "confidence": 0.0,
                    "reason": "还没有任何教材库" if not libs else "未匹配到教材库",
                    "needs_confirm": False,
                }
            )

    for r in results:
        save_match_result(
            store,
            name=r["name"],
            code=r["code"],
            tier=r["tier"],
            confidence=r["confidence"],
            reason=r["reason"],
            needs_confirm=r["needs_confirm"],
        )
    return {"courses": results, "libraries": libs}


# 给默认 matcher 用的模型客户端（webapi 启动时注入；测试直接传 matcher）
_MODEL_CLIENT: list[Any] = [None]


def set_model_client(client) -> None:
    _MODEL_CLIENT[0] = client


def library_json(lib: LibraryRef | None) -> dict | None:
    if lib is None:
        return None
    return {
        "code": lib.code,
        "name": lib.name,
        "file": lib.file,
        "chunks": lib.chunks,
        "chapters": lib.chapters,
        "chapter_nos": lib.chapter_nos,
        "level": "L3" if lib.chapter_nos == 0 else "L2",
    }
