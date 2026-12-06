# study_core · Python 版核心逻辑（第一、二、三阶段）

这是「AI 学习伙伴」核心逻辑的 Python 移植，**TS 版仍是主实现**。
三个阶段依次是：确定性算法 → SQLite 数据/记忆层 → 检索、模型调用与 HTTP 接口。

## 范围

### 第一阶段：确定性核心（纯函数，不碰 IO）

| 模块 | 内容 | 对应 TS |
| --- | --- | --- |
| `academic.py` | 校历常量、逐日 teaching_day、调休/停课展开 | `src/academic/seu-2026-2027.ts` |
| `schedule.py` | 重复日程展开、跨午夜拆分、空闲时段、冲突检测、手动日程校验 | `src/schedule/service.ts` |
| `planning.py` | 投入占比分配、当天任务、规则版排期、模型方案硬约束校验 | `src/schedule/service.ts`、`src/schedule/plan-llm.ts` |
| `progress.py` | 已学章节集合/上限、越界项分类（纯函数层） | `src/rag/progress-guard.ts`、`src/memory/chapter-progress.ts` |

### 第二阶段：SQLite 数据层与记忆层

| 模块 | 内容 | 对应 TS |
| --- | --- | --- |
| `db.py` | learner.db 表结构、科目记忆库创建、连接与事件写入 | `db/schema/learner.sql`、`src/db/migrate.ts`、`src/memory/subject-db.ts` |
| `repo_term.py` | 学期 / 校历事件 / teaching_day / 节次的幂等导入与读回 | `scripts/import-calendar.ts`、`src/academic/` |
| `repo_schedule.py` | 日程 CRUD、例外、偏好、容量、周视图（复用第一阶段） | `src/schedule/service.ts` |
| `repo_todo.py` | Todo 增删改查、完成勾选、排期提示行 | `src/memory/todo.ts` |
| `repo_subject.py` | 科目注册、AI 辅助勾选 | `src/memory/subjects.ts` |
| `repo_progress.py` | 章节进度与章节名（按科目独立库） | `src/memory/chapter-progress.ts`、`chapter-name.ts` |
| `repo_habit.py` | 习惯事件追加、`habit_evidence`、幂等重算、用户自述 | `src/memory/habit-extract.ts`、`habit-store.ts`、`habit-manual.ts` |
| `repo_mistake.py` | 错题与重做记录 | `src/memory/mistakes.ts` |

### 第三阶段：检索、模型调用与接口

| 模块 | 内容 | 对应 TS |
| --- | --- | --- |
| `retrieval.py` | FTS5 检索、LIKE 子串兜底、向量检索、RRF 融合与重排、跨库合并、章节门控 | `src/rag/search.ts` |
| `llm.py` | 五个模型角色配置、OpenAI 兼容调用、embedding、JSON 解析、环境自检 | `src/llm/models.ts`、`src/llm/client.ts` |
| `migrate.py` | 共享 learner.db → 科目记忆库的迁移（幂等 + 标记） | `src/memory/subject-db.ts` |
| `api.py` | FastAPI 接口：健康检查、周视图、日程、Todo、科目、进度、习惯、排期预览、全文检索 | `src/server.ts`（子集） |

**库的落点**（与 AGENTS §7 一致）：
- 通识记忆（`course_code IS NULL`）、日程、科目、Todo、错题、事件流都在 `learner.db`；
- 每科的习惯与章节进度在 `data/learners/<learner>-<code>.db`，跨科目不串库。

## 用法

```bash
cd python
python -m unittest discover -s tests -t . -v   # 124 个测试
python examples/week_demo.py                   # 第一阶段：第 3 周（国庆 + 调休）
python examples/db_demo.py                     # 第二阶段：建库 → 导校历 → 周视图 → 排期
python examples/api_smoke.py                   # 第三阶段：用真实 learner.db 副本跑 FastAPI
```

启动 HTTP 接口（默认读 `data/learner.db`，教材库读 `data/textbook/`）：

```bash
python -m uvicorn study_core.api:create_default_app --factory --app-dir python --port 8788
```

### Web 模式：Python 托管原前端

```bash
python -m uvicorn study_core.webapi:create_default_web_app --factory --app-dir python --port 8788
```

浏览器打开 <http://127.0.0.1:8788/>，看到的是原来的 React 界面（`web/dist` 构建产物），
数据与逻辑全部来自 Python：

| 页签 | 状态 |
| --- | --- |
| 日程表 | ✅ 周视图、上/下一周、新建/编辑/删除日程、规则版排期、清空可占用 |
| 任务清单 | ✅ 列表、筛选、新增、勾完成、删除、过期统计；**截图/文字自动识别任务** |
| 问教材 | ✅ 教材检索 + [1][2] 引用 + **科目路由**（模型只在勾选科目里挑） |
| 改错 | ✅ 流式：`meta → grade → subject → delta… → turn → done`；判定温度 0；已落库可回放 |
| 错题本 | ✅ 查看/重做/删除、**上传截图解析成错题**、原图接口 |
| 科目与进度 | ✅ 科目卡片、章节进度、改名、清空进度、习惯自述、投入占比、资源增删、添加/改名/**停用** |
| 课表导入 | ✅ 文字/截图 → 模型解析（节次换算作息）→ 代码校验 → 写日程，重复行跳过 |

模型链路：`rag.py`（问教材/解题/改错 + SSE）、`bank.py`（题库命中）、`router.py`（科目路由）、
`extractors.py`（Todo/习惯抽取）、`vision.py`（图片转录）、`timetable.py`（课表导入）、
`repo_conversation.py`（对话落库）。

**仍未移植**：教师端聚合同步（`AGGREGATOR_URL` 默认关闭）、举一反三习题集、知识点掌握度 `progress` 表。

（8787 被 TS 版占用；Python 版换 8788，避免抢端口。）

纯标准库 + 可选依赖：`fastapi/uvicorn`（接口）、`openai`（真实模型调用）。
算法层与数据层不需要任何第三方包。

## 设计约定

- **纯函数优先**：算法层不碰 IO；数据层只做读写与校验，业务判断仍留给调用方。
- **event 只追加**：习惯结论由 `rebuild_habits()` 从事件流幂等重算；用户自述（`source='manual'`）永远保留。
- **先验知识不入代码推断**：校历写在常量里，不从课表猜。
- **报错文案与 TS 一致**：校验失败返回中文人话，便于前端/日志对照。
- **模型只做判断**：解题/判对错/抽取/看图由模型做，硬约束（重叠、上限、截止日）由代码校验。

## 与 TS 的已知差异

1. **FTS 多了「子串兜底」**：TS 只用二字短语匹配，而 unicode61 会把连续中文当成一个 token
   （实测教材库里「薄膜干涉的条纹间距公式」查不到「干涉」）；Python 版增加了 `LIKE` 子串召回并参与 RRF。
   这是移植中的一处**有意改进**，需要时可以在 `retrieval.retrieve` 里去掉。
2. **仍未移植**：教师端聚合同步（`AGGREGATOR_URL` 默认关闭）、举一反三习题集、知识点掌握度 `progress` 表。
3. **`subject_meta.habit_id_base` 的 id 分段未做**：科目库内 habit id 从 1 开始，按 id 删除时要带科目定位。
4. **每周上限的分组**：TS 校验模型方案时用 `date.slice(0, 8)` 近似分组，Python 照搬并注释了位置。
5. **知识点掌握度 `progress` 表未建**（`chapter_progress` 已建）；`conversation` / `message` / `artifact` 已建。
6. **教材库构建是 Python 版新写的**：行为对齐 TS（切章/切片/题库切块），但 PDF 抽字用 PyMuPDF、DOCX 用 python-docx、PPTX 用 python-pptx，
   和 TS 的 pdfjs/mammoth 抽取结果可能有细微差异（页眉页脚、表格顺序）。

### 单独放进一个新仓库（已实测）

只把 `python/` 拷走，**API 与界面都能跑**，但要带上三样外部资产：

| 需要什么 | 怎么来 |
|---|---|
| 前端 `web/dist` | 从本仓库 `web/dist` 拷过去（静态产物；改前端仍需回本仓库构建） |
| 数据 `data/learner.db` | `python -m study_core.cli init` 新建（含校历/节次）；科目、日程可在界面里加（课表导入已移植） |
| 教材库 `data/textbook/*.db` | `python -m study_core.cli build-course --course <简称> --code <CODE>` 从 `课程/<简称>/` 构建（PDF/DOCX/PPTX/MD/TXT） |
| 模型 Key | `.env`（LLM / FAST / EMBED 三组） |
| 依赖 | `pip install -e ".[web,build]"`（fastapi / uvicorn / openai / pymupdf / python-docx / python-pptx） |

```bash
python -m study_core.cli init      # 建库 + 导入内置校历
python -m study_core.cli build-course --course 人智导论 --code AI   # 建教材库
python -m study_core.cli doctor    # 自检：数据 / 前端产物 / 教材库 / Key / 依赖
python -m study_core.cli serve --port 8788
```

### 教材库构建（Python 版）

- 素材目录：`课程/<简称>/教材|参考书|课件|题库/`（子目录递归，按目录名判类型）；
- 切章：优先按正文 `§N.M` 恢复章号（最可靠），其次「第N章」标题，再其次文件名里的「第N章」；
- 切片：按段落 ~700 字；题库按「1．0148：」题号切块，单独写成一本题库（title = `QUESTION_BANK_NAME`）；
- 向量：`EMBED_MODEL` / `EMBED_DIM`，失败会退避重试 3 次；
- 先写 `.building` 临时库、成功再替换正式库；建完会把 `subject.textbook_file` 指过去（库里有该科目时）。
- **embedding 接口不可达时**用 `--no-embed`：建 FTS 库（全文 + 子串检索仍可用），只是没有向量路。
- `--dry-run` 只统计不写文件，适合先验证 PDF 能不能抽字。

```bash
python -m study_core.cli build-course --course 人智导论 --code AI --dry-run
python -m study_core.cli build-course --course 人智导论 --code AI --no-embed
python -m study_core.cli build-all --no-embed        # 按内置映射批量建
```

**边界**：没有 `web/dist` 时 API 仍可用（`/docs` 可看），但没有界面；
没有教材库时问教材/改错退化为纯模型（无引用、无题库命中），章节进度也没有教材章节可列。

## 目录

```
python/
  pyproject.toml
  study_core/
    models.py / timeutil.py / academic.py / schedule.py / planning.py / progress.py
    db.py / repo_*.py / migrate.py
    retrieval.py / llm.py / api.py
  tests/             # 124 个 unittest
  examples/
    week_demo.py / db_demo.py / api_smoke.py
```

## 下一步（可选）

- 移植答题/判卷/习惯抽取的提示词与链路（严格按 `src/rag/`、`src/memory/habit-extract.ts`）；
- 把 `api.py` 补到与 `src/server.ts` 等价（流式输出、图片上传、题库命中）；
- 共享库 → 科目库迁移接上 `VACUUM INTO` 备份；
- 科目库 habit id 分段。
