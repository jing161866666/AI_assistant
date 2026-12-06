"""RAG 答题链：问教材（ask）、只解题（solve）、改错（review）与 SSE 流式输出。

提示词与 TS 版 `src/rag/answer.ts` 一致；检索/门控/引用编号规则也一致。
与 TS 的差异：
- 题库命中（bank）暂未移植：`source` 一律 model-only，不做"用题库答案"的短路；
- 科目路由（subject-router）暂未调用模型：前端传了科目就按它，没传就纯回答。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from typing import Any

from .retrieval import Hit

CITATION_LIMIT = 3

ASK_SYSTEM = """你是【当前科目】的助教，正在帮助学生复习。科目信息见用户消息开头的【学生画像】与【科目路由】。

规则：
1. 优先依据提供的资料作答。资料里没有的内容，直接说「资料里没有这部分」，再补充你自己的知识并标注「（非资料）」。绝不假装资料里有。
2. 凡是引用资料的地方，用 [1] [2] 这样的编号标注，编号对应资料顺序。
3. 物理/数学公式用行内 LaTeX：$F = k\\frac{q_1 q_2}{r^2}$。
4. 解题时分步骤写清楚：已知 → 求 → 用什么原理 → 代入 → 结果（带单位）。
5. 不要复述资料原文，要转成学生能看懂的解释。
6. 如果【科目路由】判断这道题更像另一门已勾选科目的题，第一句如实说明「这道题更像《X》的内容，我按当前科目资料可能讲不全」，再按题目本身作答；不要因为学生当前选的是这一科就硬把它当这科的题。
7. 篇幅控制在 400 字以内，除非题目需要更详细推导。"""

SOLVE_SYSTEM = """你是【当前科目】的老师，正在给学生讲一道题。科目信息见用户消息开头的【学生画像】与【科目路由】。

解题前你会拿到一份【题库检索结果】，它只可能处于下面四种状态之一，必须按对应规则处理：

A. 「命中且有答案」——先完整给出题库解答，再补充你自己的推导。
   你可以在题库解答基础上展开、解释、补全缺失的公式，但不能得出与题库矛盾的结论。
   如果题库解答某一步因为公式缺失而断了，标注「（题库原文此步缺失，以下为补全推导）」后补上。
B. 「命中但题库无答案」——第一句先写「题库收录了这道题（题号 X），但没有提供答案，以下为我的解答」，再求解。
C. 「相似但未确认同题」——先自行核对是不是同一道题；是就采用题库答案并说明判断依据，不是就独立求解并指出与原题的差异。
D. 「未命中」——第一句先写「题库中没有找到这道题，以下依据通用物理知识求解」，再求解。

通用规则：
1. **每一道题都必须给出完整、可独立看懂的过程**：已知 → 求 → 依据的原理/公式 → 代入 → 结果（带单位）。
   推导不得跳步，不得写「同理可得」「略」「过程从略」；每一步都要说明为什么这么做。
   宁可长也不要省——学生看的是过程，不是最终那个数。
2. 涉及教材资料的地方用 [1] [2] [3] 编号标注引用；引用编号只对应【教材资料】，
   不要给题库内容编号。资料里没有依据的结论，不要硬挂编号。
3. 公式用 $...$（行内）或 $$...$$（独立成行）。
4. 如果题目里有【图：...】描述，必须依据该描述理解几何关系，并明确说出你从中读到了什么。
5. 不要评价学生水平，不要说「你应该」。
6. 如果【学生输入】一栏给了内容，说明学生自己写了一部分，可能是答案、可能是过程、也可能是提问：
   - 若学生写的是**过程或思路**：顺着他的思路往下走，指出他这一步为什么成立/不成立，再补完剩余推导。
     不要无视他的写法另起一套，也不要直接判定对错。
   - 若学生写的是**疑问**（问「为什么」「这一步怎么来的」）：先正面回答这个疑问，再给完整解答。
   - 若学生写的是**最终答案**：核对这个答案，指出对错并给出完整推导。
7. 解答末尾必须输出「扩充解析」段（不允许省略、不允许只写一句）：

【扩充解析】
- 考点：（这道题真正在考的原理，2-3 条）
- 易错点：（学生最常见的错误形态，2-3 条，要具体到哪一步容易错）
- 同类型题思路：（下次遇到同类题的入手顺序，2-3 条）"""

DETAIL_BRIEF = """

【篇幅：精简（用户在界面上主动选的）】
只写关键步骤与结论，中间代数可以合并，省略重复展开；扩充解析每项只写 1 条。
总长控制在 600 字以内。"""

ERROR_TYPES = (
    "none",
    "concept",
    "misread",
    "boundary",
    "formula",
    "unit",
    "logic",
    "careless",
    "unknown",
)

INPUT_KINDS = ("answer", "process", "question", "empty", "unknown")

INPUT_KIND_LABEL = {
    "answer": "最终答案",
    "process": "解题过程 / 思路",
    "question": "提问 / 求助",
    "empty": "未填写",
    "unknown": "无法判断",
}

ERROR_TYPE_LABEL = {
    "none": "无错误",
    "concept": "概念不清",
    "misread": "审题出错",
    "boundary": "边界条件漏判",
    "formula": "公式记错/用错",
    "unit": "单位或量纲",
    "logic": "推导逻辑断裂",
    "careless": "计算粗心",
    "unknown": "无法判断",
}

REVIEW_RULES = """你是【当前科目】的批改助教。科目信息见用户消息开头的【学生画像】与【科目路由】。给你一道题、学生输入、以及教材资料。

第一步：判断 input_kind —— 这一步判错会让整份结果都不对。
- "answer"   学生给的是最终答案：一个数值、一个选项、一个表达式、或一句话结论。
- "process"  学生给的是解题过程、推导步骤、思路片段：写了多步但没有明确最终答案，或明确是草稿。
- "question" 学生写的是提问或求助（「这题怎么做」「为什么这一步是这样」），不是答案。
- "empty"    学生什么都没写。

第二步：按 input_kind 分流
- answer   → 执行下面的判题流程。
- process  → verdict 固定 "unsolved"，error_type 固定 "none"，cause 写「你给的是解题过程，已作为提示参考」。
  正文写成「接着你的思路」的完整详细解答：先点评他这一步为什么成立、为什么走不通，
  再补完剩余推导与最终结果，最后给【扩充解析】。不要直接判错，也不要抛开他的写法另起一套。
- question → verdict 固定 "unsolved"，error_type 固定 "none"，cause 写「你问的是思路，已按提问回答」。
  正文先正面回答这个疑问，再给完整详细解答与【扩充解析】。
- empty    → verdict 固定 "unsolved"，error_type "none"，cause 留空，正文给完整详细解答与【扩充解析】。

判题流程（仅 input_kind = "answer" 时执行，严格按顺序）：
1. 先自己独立解出这道题，得到标准答案（含数量级与单位）。
2. 把学生答案与标准答案逐项比对：数值、数量级、单位、符号、方向。
3. 只要有任意一项不一致，verdict 就不能是 "correct"。
   - 公式写对但代入错 → "wrong"，error_type "careless" 或 "unit"
   - 数量级差 10 的整数次幂 → "wrong"，error_type "unit"
   - 概念性误用 → "wrong"，error_type "concept"
4. input_kind = "answer" 时 verdict 只能是 correct / partially / wrong，不许用 "unsolved"。

详细要求（所有分流共用）：
- 正文解答必须步骤完整：已知 → 求 → 依据的原理/公式 → 代入 → 结果（带单位）。
- 禁止写「同理可得」「略」「过程从略」；每一步都要说清依据。宁可长，不要省。
- 公式用 $...$，公式里的引用编号只对应【教材资料】，最多 [1] [2] [3]。"""

REVIEW_FIELD_SPEC = """- verdict: "correct" | "partially" | "wrong" | "unsolved"
- input_kind: "answer" | "process" | "question" | "empty" | "unknown"
- error_type: "none" | "concept" | "misread" | "boundary" | "formula" | "unit" | "logic" | "careless" | "unknown"
  ⚠ 只有 verdict 为 "correct" 或 "unsolved" 时才能用 "none"；否则必须给出具体错因，不要自造其他值。
- cause: 一句话说清（50 字内）
- correction: 完整详细解答（不限字数，含【扩充解析】：考点 / 易错点 / 同类型题思路）
- hints: 字符串数组，1-3 条，下次遇到同类题要注意什么
- related_kps: 字符串数组，相关知识点名称，2-4 个
- subject_guess: 从【科目路由】的候选代码里选一个最可能属于的科目代码；都不像填 "unsure"。
  ⚠ 不要因为当前科目就是它，就默认这道题属于这个科目；这道题可能是别的科目的。"""

REVIEW_SYSTEM = f"""{REVIEW_RULES}

只输出 JSON，不要任何解释文字。字段：
{REVIEW_FIELD_SPEC}"""

_REVIEW_STREAM_FIELD_SPEC = REVIEW_FIELD_SPEC.replace(
    "- correction: 完整详细解答（不限字数，含【扩充解析】：考点 / 易错点 / 同类型题思路）",
    "- correction 不出现在 META 里：它就是你接下来输出的正文",
)

REVIEW_STREAM_SYSTEM = f"""{REVIEW_RULES}

输出格式（流式，必须严格遵守，否则前端解析不出来）：
第 1 行只放一个 JSON，用 [[META]] 开头、[[/META]] 结尾，例如：
[[META]]{{"verdict":"unsolved","input_kind":"process","error_type":"none","cause":"你给的是解题过程，已作为提示参考","hints":["先写受力分析"],"related_kps":["牛顿第二定律","匀变速直线运动"],"subject_guess":"PHY2"}}[[/META]]
从第 2 行开始直接输出正文（Markdown + LaTeX），正文相当于 correction，
必须完整、逐步、结尾含【扩充解析】。正文里不要再重复 META 或 JSON，也不要包代码块围栏。
META 字段：
{_REVIEW_STREAM_FIELD_SPEC}"""


def to_citations(hits: Sequence[Hit]) -> list[dict[str, Any]]:
    return [
        {
            "index": i + 1,
            "textbook": h.textbook,
            "chapter": h.chapter,
            "page": h.page,
            "excerpt": h.text[:160],
        }
        for i, h in enumerate(hits[:CITATION_LIMIT])
    ]


def build_material(hits: Sequence[Hit]) -> str:
    parts = []
    for i, h in enumerate(hits[:CITATION_LIMIT]):
        loc = f"{h.textbook} {h.chapter} 第{h.page}页" if h.page is not None else f"{h.textbook} {h.chapter}"
        parts.append(f"[{i + 1}] （{loc}）\n{h.text}")
    return "\n\n".join(parts)


def with_profile(text: str, profile: str | None) -> str:
    return f"{profile}\n\n{text}" if profile else text


def user_content(text: str, images: Sequence[str] | None = None) -> str | list[dict[str, Any]]:
    if not images:
        return text
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    parts.extend({"type": "image_url", "image_url": {"url": url}} for url in images)
    return parts


def strip_fence(s: str) -> str:
    m = re.search(r"```(?:json)?\s*(.*?)```", s, re.S)
    body = (m.group(1) if m else s).strip()
    start, end = body.find("{"), body.rfind("}")
    if start >= 0 and end > start:
        return body[start : end + 1]
    return body


def _as_str_array(v: Any) -> list[str]:
    return [str(x) for x in v] if isinstance(v, list) else []


def parse_review(raw: str) -> dict[str, Any]:
    """逐字段降级：模型偶尔给出枚举外的值，不能因为一个字段丢掉整份批改。"""

    try:
        data = json.loads(strip_fence(raw))
    except (json.JSONDecodeError, TypeError):
        data = {}
    verdict = data.get("verdict")
    if verdict not in ("correct", "partially", "wrong", "unsolved"):
        verdict = "wrong"
    input_kind = data.get("input_kind")
    if input_kind not in INPUT_KINDS:
        input_kind = "unknown"
    error_type = data.get("error_type")
    if error_type not in ERROR_TYPES:
        error_type = "unknown"
    return {
        "verdict": verdict,
        "input_kind": input_kind,
        "error_type": error_type,
        "cause": str(data.get("cause") or ""),
        "correction": str(data.get("correction") or ""),
        "hints": _as_str_array(data.get("hints")),
        "related_kps": _as_str_array(data.get("related_kps")),
        "subject_guess": str(data.get("subject_guess") or ""),
    }


def parse_meta(raw: str) -> tuple[dict[str, Any], bool]:
    """解析 [[META]]…[[/META]]；失败返回降级判定（degraded=True）。"""

    m = re.search(r"\[\[META\]\](.*?)\[\[/META\]\]", raw, re.S)
    if not m:
        return parse_review(""), True
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        return parse_review(""), True
    merged = {**parse_review("{}"), **{k: v for k, v in data.items() if v is not None}}
    grade = parse_review(json.dumps(merged, ensure_ascii=False))
    return grade, False


def ask(
    client,
    question: str,
    *,
    hits: Sequence[Hit],
    profile: str | None = None,
    images: Sequence[str] | None = None,
) -> dict[str, Any]:
    cfg = client.config("reason")
    if hits:
        text = with_profile(f"资料：\n{build_material(hits)}\n\n问题：{question}", profile)
    else:
        text = with_profile(f"资料：无\n\n问题：{question}", profile)
    answer = client.chat(
        "reason",
        [
            {"role": "system", "content": ASK_SYSTEM},
            {"role": "user", "content": user_content(text, images)},
        ],
        max_tokens=cfg.max_tokens,
        temperature=cfg.temperature,
    )
    return {"answer": answer, "citations": to_citations(hits), "model": cfg.model}


def ask_general(client, question: str, *, profile: str | None = None, images: Sequence[str] | None = None) -> dict[str, Any]:
    cfg = client.config("reason")
    text = with_profile(f"资料：无（这道题不在你勾选的科目里，本次不引用任何教材）\n\n问题：{question}", profile)
    answer = client.chat(
        "reason",
        [
            {"role": "system", "content": ASK_SYSTEM},
            {"role": "user", "content": user_content(text, images)},
        ],
        max_tokens=cfg.max_tokens,
        temperature=cfg.temperature,
    )
    return {"answer": answer, "citations": [], "model": cfg.model}


def _bank_snapshot(bank: dict | None) -> dict | None:
    if not bank or not bank.get("question") or bank.get("verdict") == "none":
        return None
    q = bank["question"]
    return {
        "qno": q.get("qno"),
        "kind": q.get("kind"),
        "score": bank["score"],
        "chapter": q.get("chapter") or "",
        "has_answer": bool(q.get("answer")),
    }


def _solve_messages(question, hits, student_input, profile, images, detail, bank=None):
    from .bank import bank_prompt_block

    material = build_material(hits) or "（无匹配教材资料）"
    prior = (student_input or "").strip()
    bank_text = bank_prompt_block(bank) if bank else "未命中。本次没有接入题库检索，本题由你独立求解。"
    prompt = "\n\n".join(
        p
        for p in (
            f"【题库检索结果】\n{bank_text}",
            f"【教材资料】\n{material}",
            f"【用户题目】\n{question}",
            f"【学生输入（可能不是答案，而是过程或疑问，按规则 6 处理）】\n{prior}" if prior else "",
        )
        if p
    )
    system = SOLVE_SYSTEM + (DETAIL_BRIEF if detail == "brief" else "")
    return system, with_profile(prompt, profile)


def solve(
    client,
    question: str,
    *,
    hits: Sequence[Hit],
    student_input: str | None = None,
    profile: str | None = None,
    images: Sequence[str] | None = None,
    detail: str = "full",
    speed: str = "smart",
    bank: dict | None = None,
) -> dict[str, Any]:
    role = "fast" if speed == "fast" else "reason"
    cfg = client.config(role)
    system, prompt = _solve_messages(question, hits, student_input, profile, images, detail, bank)
    answer = client.chat(
        role,
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content(prompt, images)},
        ],
        max_tokens=1600 if detail == "brief" else 4000,
        temperature=0.2,
    )
    source = "model-only"
    if bank and bank.get("question") and bank.get("verdict") != "none":
        source = "bank-answer" if bank["question"].get("answer") else "bank-no-answer"
    return {
        "answer": answer,
        "citations": to_citations(hits),
        "model": cfg.model,
        "source": source,
        "bank": _bank_snapshot(bank),
    }


def solve_stream(
    client,
    question: str,
    *,
    hits: Sequence[Hit],
    student_input: str | None = None,
    profile: str | None = None,
    images: Sequence[str] | None = None,
    detail: str = "full",
    bank: dict | None = None,
) -> Iterator[dict[str, Any]]:
    cfg = client.config("reason")
    system, prompt = _solve_messages(question, hits, student_input, profile, images, detail, bank)
    source = "model-only"
    if bank and bank.get("question") and bank.get("verdict") != "none":
        source = "bank-answer" if bank["question"].get("answer") else "bank-no-answer"
    yield {
        "type": "meta",
        "mode": "solve",
        "source": source,
        "bank": _bank_snapshot(bank),
        "citations": to_citations(hits),
        "model": cfg.model,
    }
    for delta in client.chat_stream(
        "reason",
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content(prompt, images)},
        ],
        max_tokens=1600 if detail == "brief" else 4000,
        temperature=0.2,
    ):
        yield {"type": "delta", "text": delta}
    yield {"type": "done", "model": cfg.model}


def review(
    client,
    question: str,
    my_answer: str,
    *,
    correct_answer: str | None = None,
    hits: Sequence[Hit] = (),
    profile: str | None = None,
    images: Sequence[str] | None = None,
    detail: str = "full",
) -> dict[str, Any]:
    cfg = client.config("reason")
    user = "\n\n".join(
        p
        for p in (
            f"题目：{question}",
            f"学生输入：\n{my_answer or '（空）'}",
            f"参考答案：{correct_answer}" if correct_answer else "",
            f"资料：\n{build_material(hits)}",
        )
        if p
    )
    system = REVIEW_SYSTEM + (DETAIL_BRIEF if detail == "brief" else "")
    raw = client.chat(
        "reason",
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content(with_profile(user, profile), images)},
        ],
        max_tokens=1600 if detail == "brief" else 4000,
        temperature=0,
        json_mode=True,
    )
    parsed = parse_review(raw)
    return {**parsed, "references": to_citations(hits), "raw": raw, "model": cfg.model}


def review_stream(
    client,
    question: str,
    my_answer: str,
    *,
    correct_answer: str | None = None,
    hits: Sequence[Hit] = (),
    profile: str | None = None,
    images: Sequence[str] | None = None,
    detail: str = "full",
) -> Iterator[dict[str, Any]]:
    """SSE 事件流：先 meta（citations/model），解析出 META 后立刻发 grade，正文按 delta 推。"""

    cfg = client.config("reason")
    user = "\n\n".join(
        p
        for p in (
            f"题目：{question}",
            f"学生输入：\n{my_answer or '（空）'}",
            f"参考答案：{correct_answer}" if correct_answer else "",
            f"资料：\n{build_material(hits)}",
        )
        if p
    )
    system = REVIEW_STREAM_SYSTEM + (DETAIL_BRIEF if detail == "brief" else "")
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content(with_profile(user, profile), images)},
    ]

    yield {"type": "meta", "mode": "grade", "citations": to_citations(hits), "model": cfg.model}
    buf = ""
    meta_sent = False
    for delta in client.chat_stream(
        "reason", messages, max_tokens=1600 if detail == "brief" else 4000, temperature=0
    ):
        if not meta_sent:
            buf += delta
            close = buf.find("[[/META]]")
            if close >= 0:
                raw_meta = buf[: close + len("[[/META]]")]
                rest = buf[close + len("[[/META]]") :]
                grade, degraded = parse_meta(raw_meta)
                yield {"type": "grade", "grade": grade, "degraded": degraded}
                meta_sent = True
                rest = rest.lstrip("\n")
                if rest:
                    yield {"type": "delta", "text": rest}
            continue
        yield {"type": "delta", "text": delta}

    if not meta_sent:
        grade = parse_review(buf)
        yield {"type": "grade", "grade": grade, "degraded": True}
        if buf:
            yield {"type": "delta", "text": buf}
    yield {"type": "done", "model": cfg.model}


# ───────────────────────── 画像与章节表 ─────────────────────────


def profile_text(store, course: str) -> str:
    """注入模型的画像：科目、章节进度、习惯、待办数量。与 TS profile 同源，篇幅更短。"""

    from .repo_habit import list_habits
    from .repo_progress import learned_set, max_learned
    from .repo_subject import get_subject
    from .repo_todo import list_todos

    code = course.strip().upper()
    sub = get_subject(store, code)
    learned = sorted(learned_set(store, code))
    top = max_learned(store, code)
    habits = list_habits(store, course=code, active_only=True)
    todos = [t for t in list_todos(store) if t.course_code in (None, code)]

    lines = [f"【学生画像】", f"科目：{sub.course_name if sub else code}（{code}）"]
    if learned:
        learned_txt = "、".join(str(n) for n in learned)
        lines.append(f"教材进度：已学到第 {top} 章（已学：{learned_txt}）")
        lines.append("讲授约束：优先只用已学章节的方法；必须用到未学章节时，先明确告知再给解法。")
    else:
        lines.append("教材进度：未设置（不要假设学生已学过任何章节）")
    if habits:
        parts = "；".join(f"{h['dimension']}:{h['key']}→{h['value']}" for h in habits[:8])
        lines.append(f"学习习惯：{parts}")
    if todos:
        lines.append(f"未完成待办：{len(todos)} 条")
    return "\n".join(lines)


def chapter_outline(store, course: str, textbook_dir) -> list[dict[str, Any]]:
    """教材真实章节表（章节号 + 标题）；没有教材库时返回空。"""

    from .repo_subject import get_subject

    sub = get_subject(store, course.strip().upper())
    if not sub or not sub.textbook_file or textbook_dir is None:
        return []
    path = textbook_dir / sub.textbook_file
    if not path.exists():
        return []
    import sqlite3

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [
            {"chapter_no": int(r[0]), "title": str(r[1])}
            for r in conn.execute(
                "SELECT chapter_no, title FROM chapter WHERE chapter_no IS NOT NULL ORDER BY chapter_no"
            )
        ]
    finally:
        conn.close()
