"""科目路由：模型只在「已勾选允许 AI 辅助」的科目里挑一个，代码做白名单校验。

对应 TS 的 `src/rag/subject-router.ts`。分工：
- "这道题属于哪一科" = 判断 → 模型；
- "能不能写进这一科" = 硬约束 → 代码（白名单 + 用户确认）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .repo_progress import max_learned
from .repo_subject import list_subjects

ROUTE_SYSTEM = """你是教务分科助手。只做一件事：判断一道题属于下面哪门课。
只从给定的科目代码里选一个；都不像就填 "unsure"。不要解释，不要自造科目代码。
只输出 JSON：{"subject_guess":"代码或 unsure"}"""


@dataclass(slots=True)
class Candidate:
    code: str
    name: str
    max_chapter_no: int | None
    textbook_ready: bool
    chapters: int


def ai_candidates(store, textbook_dir=None) -> list[Candidate]:
    out: list[Candidate] = []
    for s in list_subjects(store):
        if not s.ai_enabled:
            continue
        chapters = 0
        ready = bool(s.textbook_file)
        if ready and textbook_dir is not None:
            path = textbook_dir / s.textbook_file
            if path.exists():
                import sqlite3

                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                try:
                    chapters = int(
                        conn.execute(
                            "SELECT COUNT(*) c FROM chapter WHERE chapter_no IS NOT NULL"
                        ).fetchone()[0]
                    )
                finally:
                    conn.close()
        out.append(
            Candidate(
                code=s.course_code,
                name=s.course_name,
                max_chapter_no=max_learned(store, s.course_code),
                textbook_ready=ready,
                chapters=chapters,
            )
        )
    return out


def routing_text(current: dict, candidates: list[Candidate]) -> str:
    lines = ["【科目路由】", f"当前科目：{current['code']} {current['name']}"]
    if not candidates:
        lines.append("用户还没有勾选任何允许 AI 辅助的科目：subject_guess 固定填 unsure，不要猜。")
        return "\n".join(lines)
    lines.append("用户勾选允许 AI 辅助的科目（subject_guess 只能从这些代码里选）：")
    for c in candidates:
        progress = "还没设进度" if c.max_chapter_no is None else f"已学到第 {c.max_chapter_no} 章"
        kb = f"知识库 {c.chapters} 章" if c.textbook_ready else "知识库未构建"
        lines.append(f"- {c.code} {c.name}（{progress}；{kb}）")
    lines.extend(
        [
            "判定规则：",
            "1. 按题目内容判断它属于哪一科，不要因为「当前科目」是它，就默认这道题属于它。",
            "2. subject_guess 只填一个科目代码（大写，如上表），没有任何候选贴合时填 unsure。",
            "3. 这一步只判断题目归属，不影响你继续按题目本身作答。",
        ]
    )
    return "\n".join(lines)


def _norm_name(s: str) -> str:
    return re.sub(r"\s+", "", s or "").replace("（", "").replace("）", "").replace("(", "").replace(")", "").lower()


def match_guess(raw: str, candidates: list[Candidate]) -> Candidate | None:
    guess = str(raw or "").strip()
    if not guess:
        return None
    low = guess.lower()
    if low in ("unsure", "unknown", "none", "不确定"):
        return None
    upper = guess.upper()
    by_code = next((c for c in candidates if c.code == upper), None)
    if by_code:
        return by_code
    by_embedded = next(
        (c for c in candidates if re.search(rf"(^|[^A-Z0-9]){re.escape(c.code)}([^A-Z0-9]|$)", upper)),
        None,
    )
    if by_embedded:
        return by_embedded
    norm = _norm_name(guess)
    exact = next((c for c in candidates if _norm_name(c.name) == norm), None)
    if exact:
        return exact
    contained = next(
        (c for c in candidates if len(_norm_name(c.name)) >= 4 and _norm_name(c.name) in norm),
        None,
    )
    return contained


def resolve_route(candidates: list[Candidate], current: dict, raw_guess: str) -> dict:
    hit = match_guess(raw_guess, candidates)
    if hit is None:
        return {
            "raw": raw_guess,
            "currentCode": current["code"],
            "currentName": current["name"],
            "code": None,
            "name": None,
            "mismatch": False,
            "reason": (
                f"模型给出「{raw_guess[:30]}」，但不在已勾选科目里，按未归类处理"
                if str(raw_guess).strip()
                else "模型没有给出科目判断（按未归类处理）"
            ),
        }
    mismatch = hit.code != current["code"]
    return {
        "raw": raw_guess,
        "currentCode": current["code"],
        "currentName": current["name"],
        "code": hit.code,
        "name": hit.name,
        "mismatch": mismatch,
        "reason": (
            f"这道题判为《{hit.name}》（{hit.code}），不是当前科目《{current['name']}》"
            if mismatch
            else f"科目与当前一致（{hit.name}）"
        ),
    }


def route_question(client, question: str, candidates: list[Candidate], current: dict) -> str:
    """单独给「问教材」用的分科小调用（它没有结构化 META）。"""

    if not candidates:
        return ""
    cfg = client.config("extract")
    listing = "\n".join(
        f"- {c.code} {c.name}" + ("" if c.textbook_ready else "（暂无教材库）") for c in candidates
    )
    raw = client.chat(
        "extract",
        [
            {"role": "system", "content": ROUTE_SYSTEM},
            {
                "role": "user",
                "content": (
                    f"可选科目：\n{listing}\n\n当前科目：{current['code']} {current['name']}\n"
                    f"题目：\n{question[:1200]}"
                ),
            },
        ],
        max_tokens=60,
        temperature=0,
        json_mode=True,
    )
    try:
        return str(json.loads(raw).get("subject_guess") or "")
    except json.JSONDecodeError:
        return ""
