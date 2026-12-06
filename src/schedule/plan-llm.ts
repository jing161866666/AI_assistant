import type { DatabaseSync } from "node:sqlite";
import { z } from "zod";
import { llm } from "../llm/client.js";
import { getLlmConfig } from "../llm/models.js";
import { preferWindowLabel, preferWindowRange, todoPlanLines } from "../memory/todo.js";
import {
  addDays,
  busyIntervalsOf,
  classMinutesOn,
  expandOccurrences,
  freeSlotsOn,
  isLabCourse,
  isPeCourse,
  listCapacity,
  listQuietWindows,
  pickTask,
  quietWindowsFor,
  tasksForDay,
  toMin,
  toTime,
} from "./service.js";

/**
 * 让模型出排期方案，代码只做校验。
 *
 * 分工（AGENTS §一"模型给方案 + 代码做校验"）：
 * - 模型：决定「哪天几点、学哪门、干什么」——这属于判断，规则写不出来
 * - 代码：绝不撞课、不超单次上限、不超每日/每周上限、块之间不重叠
 *
 * 模型给的块只要有一条硬约束不满足，就**丢回**并在 dropped 里说明原因，
 * 不静默修正——用户看到的必须是"哪条没通过、为什么"。
 */

export const PLAN_BLOCK_KINDS = ["preview", "review", "practice", "netcourse", "study"] as const;

/** 材料的来源：已有资源 / 让 AI 生成 / 推荐参考书 / 暂无 */
export const SOURCE_KINDS = ["existing", "ai_generated", "reference_book", "none"] as const;

export const proposedBlockSchema = z.object({
  date: z
    .string()
    .regex(/^\d{4}-\d{2}-\d{2}$/)
    .catch(""),
  start: z
    .string()
    .regex(/^\d{2}:\d{2}$/)
    .catch(""),
  end: z
    .string()
    .regex(/^\d{2}:\d{2}$/)
    .catch(""),
  course_code: z.string().nullable().catch(null),
  kind: z.enum(PLAN_BLOCK_KINDS).catch("study"),
  task: z.string().catch(""),
  /**
   * 材料从哪来：existing = 画像里已有的网课/教辅；ai_generated = 让 AI 出题；
   * reference_book = 建议某本参考书；none = 没想好
   */
  source_kind: z.enum(SOURCE_KINDS).catch("none"),
  /** 具体材料名：网课名+第几讲 / 教辅名+章节 / 建议的书名 */
  source_ref: z.string().catch(""),
  reason: z.string().catch(""),
  /** 这条块对应哪条 Todo（清单里的 #编号）；不是 Todo 时为 null */
  todo_id: z.number().int().nullable().catch(null),
});

export const planProposalSchema = z.object({
  plan: z.array(proposedBlockSchema).catch([]),
});

export type ProposedBlock = z.infer<typeof proposedBlockSchema>;

export interface PlanGuardOptions {
  from: string;
  to: string;
  perDayMinutes: number;
  minChunk: number;
  maxChunk: number;
  /** 每周学习时长上限（分钟）；null = 不限 */
  weekCap: number | null;
  /** 允许多少分钟误差（模型常把 25 分钟写成 30） */
  tolerance?: number;
}

export interface AcceptedBlock {
  date: string;
  start: string;
  end: string;
  minutes: number;
  course_code: string | null;
  kind: (typeof PLAN_BLOCK_KINDS)[number];
  task: string;
  /** 材料来源：已有 / AI 生成 / 建议参考书 / 未定 */
  source_kind: (typeof SOURCE_KINDS)[number];
  /** 具体材料名与位置 */
  source_ref: string;
  reason: string;
  /** 对应 Todo id；null = 不是清单任务 */
  todo_id: number | null;
}

export interface RejectedBlock {
  block: ProposedBlock;
  why: string;
}

/** 已排进方案、但总时长不够覆盖预计耗时的 Todo */
export interface TodoShortfall {
  todo_id: number;
  title: string;
  due_date: string;
  planned: number;
  needed: number;
}

export interface GuardResult {
  accepted: AcceptedBlock[];
  rejected: RejectedBlock[];
  /** 排了但没排满的 Todo：必须让用户看见，不能假装完成 */
  todoShortfall: TodoShortfall[];
}

/**
 * 模型经常不填 source_kind（返回 none）。这里按内容补：
 * 提到已有资源名 → existing；提到题库/教辅/书 → reference_book；
 * 提到出题/生成 → ai_generated；什么都没有 → none。
 * 只是补齐标签，不改任务内容。
 */
export function inferSourceKind(
  db: DatabaseSync,
  task: string,
  sourceRef: string,
  given: ProposedBlock["source_kind"],
): ProposedBlock["source_kind"] {
  if (given !== "none") return given;
  const text = `${task} ${sourceRef}`;
  const titles = db.prepare("SELECT title FROM course_resource").all() as unknown as Array<{
    title: string;
  }>;
  if (titles.some((t) => t.title && text.includes(t.title))) return "existing";
  if (/题库|教辅|参考书|教材|第\s*\d+\s*章|习题/.test(text)) return "reference_book";
  if (/生成|出题|自拟|我来出/.test(text)) return "ai_generated";
  return "none";
}

/**
 * 硬约束校验：这是"必须等于/不能重叠"那类判断，只能写代码（AGENTS §三）。
 */
export function validateProposal(
  db: DatabaseSync,
  proposal: ProposedBlock[],
  opts: PlanGuardOptions,
): GuardResult {
  const tol = opts.tolerance ?? 5;
  const occs = expandOccurrences(db, opts.from, opts.to);
  const perDay = new Map<string, number>();
  /** 每天上课分钟数（体育除外）：上课也算学习时间，要计入每日上限 */
  const classMin = new Map<string, number>();
  for (const o of occs) {
    if (o.category !== "academic" || isPeCourse(o.title)) continue;
    const n = Math.max(0, toMin(o.end) - toMin(o.start));
    classMin.set(o.date, (classMin.get(o.date) ?? 0) + n);
  }
  const usedPerDay = new Map<string, Array<[number, number]>>();
  const weekUsed = new Map<string, number>();
  const accepted: AcceptedBlock[] = [];
  const rejected: RejectedBlock[] = [];

  /** 未完成 Todo：截止日与期望时段都是硬约束，代码必须自己判，不能只信提示词 */
  const todoRows = db
    .prepare(
      `SELECT id, title, course_code, due_date, est_minutes, prefer_window
       FROM todo WHERE done = 0`,
    )
    .all() as unknown as Array<{
    id: number;
    title: string;
    course_code: string | null;
    due_date: string;
    est_minutes: number;
    prefer_window: string;
  }>;
  const todoMap = new Map(todoRows.map((t) => [t.id, t]));
  /** 每条 Todo 被排进方案的总分钟数，用于判断"排了但没排满" */
  const plannedByTodo = new Map<number, number>();

  // 按时间顺序处理，先到先得（后到的重叠块被拒）
  const sorted = [...proposal].sort((a, b) =>
    a.date === b.date ? a.start.localeCompare(b.start) : a.date.localeCompare(b.date),
  );

  /**
   * Todo 块超过单次上限时由代码切开，而不是整块丢掉。
   * 实测模型会写「18:00-19:30 做 90 分钟实验报告」，而单次上限 60——
   * 这是纯算术拆分（同一段连续时间），不该让用户为模型的加法失误买单。
   * 切出来的每一块仍然逐条过后面的全部硬约束。
   */
  const expanded: ProposedBlock[] = [];
  for (const b of sorted) {
    if (b.todo_id != null && /^\d{2}:\d{2}$/.test(b.start) && /^\d{2}:\d{2}$/.test(b.end)) {
      const total = toMin(b.end) - toMin(b.start);
      if (total > opts.maxChunk + tol) {
        const n = Math.ceil(total / opts.maxChunk);
        const base = Math.floor(total / n);
        if (base >= opts.minChunk) {
          let cur = toMin(b.start);
          for (let i = 0; i < n; i++) {
            const len = i === n - 1 ? toMin(b.end) - cur : base;
            expanded.push({ ...b, start: toTime(cur), end: toTime(cur + len) });
            cur += len;
          }
          continue;
        }
      }
    }
    expanded.push(b);
  }

  for (const b of expanded) {
    if (!b.date || !b.start || !b.end) {
      rejected.push({ block: b, why: "日期或时间格式不对（要 YYYY-MM-DD / HH:MM）" });
      continue;
    }
    if (!/^\d{2}:\d{2}$/.test(b.start) || !/^\d{2}:\d{2}$/.test(b.end)) {
      rejected.push({ block: b, why: `时间格式不对（要 HH:MM，收到 ${b.start}-${b.end}）` });
      continue;
    }
    if (b.date < opts.from || b.date > opts.to) {
      rejected.push({ block: b, why: `不在排期区间 ${opts.from}~${opts.to} 内` });
      continue;
    }
    const s = toMin(b.start);
    const e = toMin(b.end);
    const minutes = e - s;
    if (minutes < opts.minChunk) {
      rejected.push({ block: b, why: `只有 ${minutes} 分钟，短于最小块 ${opts.minChunk} 分钟` });
      continue;
    }
    if (minutes > opts.maxChunk + tol) {
      rejected.push({ block: b, why: `${minutes} 分钟超过单次上限 ${opts.maxChunk} 分钟` });
      continue;
    }

    /**
     * Todo 的两条硬约束（用户明确要求）：
     *   1) 必须在截止日**之前**完成——排在截止日当天也算违约；
     *   2) 必须排进用户写的"期望时段"里。
     * 模型可能忽略提示词，所以这里必须逐条校验并给出可读原因。
     */
    const todo = b.todo_id == null ? null : todoMap.get(b.todo_id);
    if (b.todo_id != null && !todo) {
      rejected.push({
        block: b,
        why: `清单里没有 #${b.todo_id} 这条未完成任务（可能已完成、已删除，或编号写错）`,
      });
      continue;
    }
    if (todo) {
      if (b.date >= todo.due_date) {
        rejected.push({
          block: b,
          why: `「${todo.title}」截止 ${todo.due_date}，必须在截止日之前完成；排在 ${b.date} 已经来不及`,
        });
        continue;
      }
      const range = preferWindowRange(todo.prefer_window);
      if (range && (s < range.start || e > range.end)) {
        rejected.push({
          block: b,
          why: `「${todo.title}」期望在 ${preferWindowLabel(todo.prefer_window)} 完成，${b.start}-${b.end} 不在这个时段`,
        });
        continue;
      }
      if (
        todo.course_code &&
        b.course_code &&
        b.course_code.toUpperCase() !== todo.course_code.toUpperCase()
      ) {
        rejected.push({
          block: b,
          why: `「${todo.title}」属于 ${todo.course_code}，不能排成 ${b.course_code}`,
        });
        continue;
      }
    }
    const courseCode = b.course_code ?? todo?.course_code ?? null;

    // 撞课/撞已锁定的安排：先判重叠，再判预习/复习时机，否则会给用户误导性的原因
    const busy = busyIntervalsOf(occs, b.date);
    if (busy.some(([bs, be]) => s < be && e > bs)) {
      rejected.push({ block: b, why: "与已有安排（课程/睡眠/已保存的计划）重叠" });
      continue;
    }

    /** 当天这门课的节次（预习/复习/实验的时机都以它为准） */
    const sameCourseToday = occs.filter(
      (o) =>
        o.date === b.date &&
        o.category === "academic" &&
        (o.course_code ?? "").toUpperCase() === (courseCode ?? "").toUpperCase(),
    );

    /**
     * 预习只能课前、复习只能课后（用户明确要求：禁止课前复习、禁止课后预习）。
     * 模型不按提示词走时，这里必须把它丢回去。
     */
    if (b.kind === "preview" && courseCode) {
      if (sameCourseToday.length === 0) {
        rejected.push({
          block: b,
          why: "预习要排在当天这门课之前，但这一天没有这门课",
        });
        continue;
      }
      const first = Math.min(...sameCourseToday.map((o) => toMin(o.start)));
      if (e > first) {
        rejected.push({
          block: b,
          why: `预习必须在「${sameCourseToday[0]!.title}」开始（${toTime(first)}）之前结束，这块到 ${b.end}`,
        });
        continue;
      }
    }
    if (b.kind === "review" && courseCode && sameCourseToday.length > 0) {
      const last = Math.max(...sameCourseToday.map((o) => toMin(o.end)));
      if (s < last) {
        rejected.push({
          block: b,
          why: `复习必须等「${sameCourseToday[0]!.title}」结束（${toTime(last)}）之后开始；课前复习不允许`,
        });
        continue;
      }
    }

    /**
     * 实验数据处理：必须做完实验之后。只对非 Todo 块生效——
     * Todo 有自己的截止日和完成情况，用户自己负责。
     */
    if (!todo && /实验/.test(b.task) && /数据|处理|报告|结果|误差/.test(b.task)) {
      const code = (courseCode ?? "").toUpperCase();
      const labs = occs.filter(
        (o) =>
          o.category === "academic" &&
          isLabCourse(o.title) &&
          (!code || (o.course_code ?? "").toUpperCase() === code) &&
          o.date <= b.date,
      );
      if (labs.length === 0) {
        rejected.push({
          block: b,
          why: "排期区间里没有实验课，不能排实验数据处理",
        });
        continue;
      }
      const lastLab = labs.reduce((a, c) =>
        c.date > a.date || (c.date === a.date && toMin(c.end) > toMin(a.end)) ? c : a,
      );
      if (b.date === lastLab.date && s < toMin(lastLab.end)) {
        rejected.push({
          block: b,
          why: `实验数据处理必须等「${lastLab.title}」结束（${lastLab.end}）之后，这块 ${b.start} 就开始了`,
        });
        continue;
      }
    }

    // 「不想学」的时段：硬排除。提示词里已经说过，但模型仍可能排进来，
    // 所以必须有代码兜底——否则用户设的"午休/晚上不想学"只是建议。
    const quietHit = quietWindowsFor(db, b.date).find((q) => s < q.endMin && e > q.startMin);
    if (quietHit) {
      rejected.push({
        block: b,
        why: `落在你说了不想学的时段（${quietHit.label}），该时段不排学习`,
      });
      continue;
    }

    // 必须是真正的空闲时段内
    const free = freeSlotsOn(db, occs, b.date, { minMinutes: opts.minChunk });
    const insideFree = free.some((f) => s >= toMin(f.start) && e <= toMin(f.end));
    if (!insideFree) {
      rejected.push({ block: b, why: "落在不可用时段（不在有效学习时间内或总时长为空）" });
      continue;
    }

    // 同一天内块之间不重叠
    const dayUsed = usedPerDay.get(b.date) ?? [];
    if (dayUsed.some(([bs, be]) => s < be && e > bs)) {
      rejected.push({ block: b, why: "与同一天已接受的其他块重叠" });
      continue;
    }

    // 每日总量：上课时间也计入（体育课除外）
    const dayTotal = perDay.get(b.date) ?? 0;
    const classMinutes = classMin.get(b.date) ?? 0;
    if (classMinutes + dayTotal + minutes > opts.perDayMinutes + tol) {
      rejected.push({
        block: b,
        why:
          `当天上课 ${classMinutes} 分钟 + 已排 ${dayTotal} 分钟，再加 ${minutes} 超过每日上限 ${opts.perDayMinutes}` +
          `（上课时间也计入学习时长，体育课除外）`,
      });
      continue;
    }

    // 每周总量
    if (opts.weekCap != null) {
      const wk = b.date.slice(0, 8); // 周内的粗略分组：按自然周近似即可，精确周次已由区间保证
      const used = weekUsed.get(wk) ?? 0;
      if (used + minutes > opts.weekCap) {
        rejected.push({ block: b, why: `本周已排 ${used} 分钟，超过每周上限 ${opts.weekCap}` });
        continue;
      }
      weekUsed.set(wk, used + minutes);
    }

    dayUsed.push([s, e]);
    usedPerDay.set(b.date, dayUsed);
    perDay.set(b.date, dayTotal + minutes);
    accepted.push({
      date: b.date,
      start: toTime(s),
      end: toTime(e),
      minutes,
      course_code: courseCode,
      kind: b.kind,
      task: b.task,
      source_kind: inferSourceKind(db, b.task, b.source_ref, b.source_kind),
      source_ref: b.source_ref,
      reason: b.reason,
      todo_id: b.todo_id ?? null,
    });
    if (todo) plannedByTodo.set(todo.id, (plannedByTodo.get(todo.id) ?? 0) + minutes);
  }

  /** 排进方案但总时长不够：不能说"完成了"，要让用户知道还差多少 */
  const todoShortfall: TodoShortfall[] = [];
  for (const t of todoRows) {
    // 截止日超出本次排期区间的任务，不要求这周就排；区间内到期/已过期的必须交代
    if (t.due_date > opts.to) continue;
    const planned = plannedByTodo.get(t.id) ?? 0;
    if (planned < t.est_minutes) {
      todoShortfall.push({
        todo_id: t.id,
        title: t.title,
        due_date: t.due_date,
        planned,
        needed: t.est_minutes,
      });
    }
  }

  return { accepted, rejected, todoShortfall };
}

const SYSTEM = `你在给一个大学生排本周的学习日程。只输出 JSON。

硬约束（违反任何一条都算失败）：
1. 只能排在给你的【空闲时段】里，绝不能和课程/睡眠重叠。
2. 单块时长在 minChunk~maxChunk 之间；**每天的上课时间也算学习时间**（体育课除外），
   也就是「上课分钟 + 当天所有自习块分钟」不能超过 perDayMinutes。
3. 同一天的块之间不能重叠。
4. 优先排在【偏好时段】里（用户自己说的"这个点我想学什么"最可信）。
5. **每块必须写清学科名**：task 以课程全名开头，写成「学科名：具体内容」
   （如「数据结构：第 10 章 3.1-3.5 题」）。**禁止只写章节号/题号**。
6. **预习/复习的时机是硬约束，不许反着排**：
   - 课前只能预习（kind=preview），块必须在这门课**开始之前结束**；
   - 课后只能复习（kind=review），块必须在这门课**结束之后开始**；
   - **禁止课前复习、禁止课后预习课上内容**；
   - 当天没有这门课的日子不排 review（隔天补的复习欠账除外）。
7. 有课的日子：课前空档排预习，课后空档排复习；没课的日子排作业/网课（practice / netcourse）。
8. **实验数据处理**（task 写「学科名：实验数据处理」）：必须排在**实验课结束之后**
   （当天实验结束后的空档，或更晚的日子）；绝不许排在实验开始前，也不许与实验重叠。
9. 按【投入占比】分配时长：占比高的课多排，占比 0 的课（水课）一块都不排。
10. 有网课资源（netcourse）的科目，没课日优先排 kind=netcourse。
11. **必须排满（允许 ±60 分钟）**：每天自习块的总分钟数目标是
    perDayMinutes − 当天上课分钟（体育除外），差 60 分钟以内都算合格；
    但**别一天只排 2 块 60 分钟就停**——剩余空档还够就继续排。一周内每门
    "有课或有投入占比"的科目至少覆盖一次。
12. 每块必须写清三件事：
    - task：学科名 + 学什么（章节号/题型/题号范围，如「数据结构：第 10 章 3.1-3.5 题」），
      **一句话，≤30 字**，别写成段落；
    - source_kind：材料从哪来 —— existing（画像里已有的网课/教辅）/ ai_generated（让 AI 出题）/
      reference_book（建议某本参考书）/ none；
    - source_ref：具体名字与位置（如"CS50 第 3 讲""清华大学物理题库 第 10 章"）。
    画像里有现成材料就用 existing；没有就自己给建议（ai_generated 或 reference_book），
    并在 reason 里说明"这份是我建议的，你还没上传"。
13. **不要一天排两块一样的复习**：复习最多占当天一半时间，
    剩下的给做题、看网课、写代码。
14. **【不能学习的时段】一块都不许排**：用户明确说了那段时间不想学（午休、晚饭、通勤、洗漱）。
    这些时段已经从【空闲时段】里扣掉了；你如果仍把块放进去，代码会拒收并回你原因。
    与其挤进这些时段，不如当天少排一块，并在 reason 里写"剩下的时间属于休息"。
15. **【未完成 Todo】必须优先安排**：按截止日从早到晚处理。
    - **Todo 优先于一切预习/复习/网课**：当天时间不够时先砍 preview/review/netcourse 块，
      不许为了排预习复习把 Todo 挤掉；每个 Todo 都要在截止日前排够预计耗时。
    - 每块必须带 todo_id（就是清单里的 #编号，如 #2）。不是 Todo 的块写 null。
    - **截止日之前必须完成**：所有相关块的 date 必须**严格早于** due_date；
      排在截止日当天算违约，代码会拒收。
    - **必须放进"期望时段"**：清单里写了「期望时段 晚上 18:00-24:00」就只能在 18 点后开始；
      写「上午」就只能 06:00-12:00 内。代码会按区间拒收，不要试探。
    - 预计耗时超过单块上限时**自己拆成相邻两块**（如 90 分钟 → 45+45），
      不要写一块超长块（代码虽然会帮你切，但你自己排更可控）。
    - 截止前可用空档不够时，宁可少排并在 reason 里写清「差 X 分钟，建议提前开始或改截止日」，
      也不许排到截止日当天或期望时段之外。
    - Todo 全部排完后，剩余空档再按投入占比安排预习/复习/做题/网课。

输出格式：
{"plan":[{"date":"2026-10-28","start":"19:00","end":"20:00","course_code":"DS","kind":"practice","todo_id":2,"task":"数据结构：第 8 章 8.1-8.3 题","reason":"任务 #2 截止 10-30，期望晚上；今天 19-20 有空档"}]}
task 必须带学科名，并具体到学什么（章节/题型），不要只写"学习"或只写"第 10 章"。`;

export interface BuildContextInput {
  from: string;
  to: string;
  perDayMinutes: number;
  profileText: string;
  minChunk: number;
  maxChunk: number;
}

/** 把「空闲时段 + 偏好 + 进度」整理成给模型看的事实 */
export function buildPlanContext(
  db: DatabaseSync,
  input: BuildContextInput,
): { text: string; days: string[]; todoCount: number } {
  const occs = expandOccurrences(db, input.from, input.to);
  const lines: string[] = [
    `排期区间：${input.from} ~ ${input.to}；每天最多 ${input.perDayMinutes} 分钟` +
      `（**上课时间也算进这 ${input.perDayMinutes} 分钟，体育课除外**）；` +
      `单块 ${input.minChunk}~${input.maxChunk} 分钟。`,
    "",
    "注意：预习只能排在当天那门课开始之前，复习只能排在当天那门课结束之后；",
    "实验数据处理只能排在实验课结束之后；每块 task 必须带学科名。",
    "",
    "【学生画像（习惯/进度/资源）】",
    input.profileText.slice(0, 2600),
  ];

  const days: string[] = [];
  // 显式给"可用材料清单"和"缺什么"：模型要据此决定 source_kind，不能凭空说"用第 3 讲"
  const res = db
    .prepare(
      `SELECT course_code, kind, title, local_status, progress FROM course_resource
       ORDER BY course_code IS NULL, course_code, kind`,
    )
    .all() as unknown as Array<{
    course_code: string | null;
    kind: string;
    title: string;
    local_status: string;
    progress: number | null;
  }>;
  if (res.length > 0) {
    const label: Record<string, string> = {
      netcourse: "网课",
      guidebook: "教辅",
      textbook: "教材",
      other: "其它",
    };
    lines.push("", "【可用学习材料（source_kind=existing 只能用这里的）】");
    for (const r of res) {
      const state =
        r.local_status === "missing"
          ? "⚠缺文件（不能当已有材料用）"
          : r.local_status === "uploaded"
            ? "已上传"
            : r.local_status === "available"
              ? "可用"
              : "状态未知";
      lines.push(
        `- [${label[r.kind] ?? r.kind}] ${r.title}${r.course_code ? `（${r.course_code}）` : "（通识）"}` +
          ` · ${state}${r.progress != null ? ` · 进度 ${Math.round(r.progress * 100)}%` : ""}`,
      );
    }
  } else {
    lines.push(
      "",
      "【可用学习材料】暂无（没有网课/教辅登记）→ 只能用 source_kind=ai_generated 或 reference_book",
    );
  }
  // 未完成 Todo 必须让模型看见：这是"这周到底要交什么"的硬输入，
  // 只在提示词里写"记得看看作业"是不够的。
  const today = localToday();
  const todo = todoPlanLines(db, today);
  if (todo.total > 0) {
    lines.push(
      "",
      `【未完成 Todo（共 ${todo.total} 条，按截止日从早到晚；必须优先排）】`,
      ...todo.lines,
    );
    if (todo.total > todo.count) {
      lines.push(`（只列出最近 ${todo.count} 条，其余 ${todo.total - todo.count} 条未展示）`);
    }

    /**
     * 把"截止前到底还有多少可用时间"直接算给模型：
     * 只列截止日说明不了能不能按时完成，模型容易把任务排到截止日当天。
     * 可用分钟数按**期望时段**裁剪，模型据此决定拆块或说明排不下。
     */
    const avail: string[] = [];
    for (const t of todo.rows) {
      const range = preferWindowRange(t.prefer_window);
      let free = 0;
      for (let d = input.from; d <= input.to && d < t.due_date; d = addDays(d, 1)) {
        for (const slot of freeSlotsOn(db, occs, d, { minMinutes: input.minChunk })) {
          if (slot.penalty !== 0) continue;
          const a = Math.max(toMin(slot.start), range?.start ?? 0);
          const b2 = Math.min(toMin(slot.end), range?.end ?? 24 * 60);
          if (b2 > a) free += b2 - a;
        }
      }
      avail.push(
        `- #${t.id} ${t.title}：截止 ${t.due_date}，期望 ${preferWindowLabel(t.prefer_window)}；` +
          `截止前可用 ${free} 分钟 / 需要 ${t.est_minutes} 分钟` +
          (free < t.est_minutes ? " ⚠ 排不下：建议提前开始或缩小任务，不许排到截止日当天" : ""),
      );
    }
    lines.push("", "【截止前可用空档（代码计算，按这个判断能不能按时完成）】", ...avail);
  } else {
    lines.push("", "【未完成 Todo】暂无");
  }

  // 「不想学」的时段要**明说**，不能只靠"空档里没有这段"让模型自己猜。
  // 只隐去空档时，模型会以为是课、也可能把相邻空档硬凑成跨过午休的长块。
  const quiet = listQuietWindows(db);
  if (quiet.length > 0) {
    lines.push("", "【不能学习的时段（用户明确说了，绝对不许排）】");
    const WD = ["一", "二", "三", "四", "五", "六", "日"];
    for (const q of quiet) {
      const from = WD[q.weekday - 1] ?? String(q.weekday);
      const to = WD[(q.weekdayTo ?? q.weekday) - 1] ?? String(q.weekdayTo ?? q.weekday);
      const days = q.weekday === (q.weekdayTo ?? q.weekday) ? `周${from}` : `周${from}~周${to}`;
      lines.push(`- ${days} ${q.label}`);
    }
  }

  lines.push("", "【每天的空闲时段】");
  for (let d = input.from; d <= input.to; d = addDays(d, 1)) {
    days.push(d);
    const free = freeSlotsOn(db, occs, d, { minMinutes: input.minChunk })
      .filter((s) => s.penalty === 0)
      .map((s) => `${s.start}-${s.end}`);
    const classes = occs
      .filter((o) => o.date === d && o.category === "academic")
      .map(
        (o) =>
          `${o.start}-${o.end} ${o.title}${isLabCourse(o.title) ? "（实验）" : ""}` +
          (isPeCourse(o.title) ? "（体育，不计学习时长）" : ""),
      );
    const classMinutes = classMinutesOn(occs, d);
    lines.push(
      `${d}：${classes.length > 0 ? `有课（${classes.join("；")}）` : "没课"}；` +
        `上课已占 ${classMinutes} 分钟（计入学习时长，今天还需自习 ` +
        `${Math.max(0, input.perDayMinutes - classMinutes)} 分钟）；` +
        `空档 ${free.length > 0 ? free.join("、") : "无"}`,
    );
  }
  return { text: lines.join("\n"), days, todoCount: todo.count };
}

/** 把 busy 区间取补集：返回 [0,1440) 里长度 ≥ minChunk 的空闲段 */
function gapSegments(busy: Array<[number, number]>, minChunk: number): Array<[number, number]> {
  const merged = [...busy].sort((a, b) => a[0] - b[0]);
  const out: Array<[number, number]> = [];
  let cursor = 0;
  for (const [s, e] of merged) {
    if (s - cursor >= minChunk) out.push([cursor, s]);
    cursor = Math.max(cursor, e);
  }
  if (24 * 60 - cursor >= minChunk) out.push([cursor, 24 * 60]);
  return out;
}

export interface FillGapsInput {
  from: string;
  to: string;
  perDayMinutes: number;
  minChunk: number;
  maxChunk: number;
  /** 块之间至少留几分钟休息 */
  breakMinutes?: number;
  allow: Set<string> | null;
  names: Record<string, string>;
}

/**
 * 模型经常只排一两块就停（perDay=360 却每天只给 120）。
 * 这里用规则版的任务生成逻辑，把「perDay - 上课 - 已排」的缺口补进剩余空档；
 * reason 标明「模型没排满，自动补齐」，用户能看出来源。
 */
export function fillPlanGaps(
  db: DatabaseSync,
  accepted: AcceptedBlock[],
  input: FillGapsInput,
): AcceptedBlock[] {
  const occs = expandOccurrences(db, input.from, input.to);
  const breakMin = Math.max(0, input.breakMinutes ?? 5);
  /** 用户不要求严丝合缝：最终比目标少 60 分钟以内都算排满，不用再补 */
  const tol = 60;
  const out: AcceptedBlock[] = [];

  for (let d = input.from; d <= input.to; d = addDays(d, 1)) {
    const dayBlocks = accepted.filter((a) => a.date === d);
    const placed = dayBlocks.reduce((n, a) => n + a.minutes, 0);
    const remaining = input.perDayMinutes - classMinutesOn(occs, d) - placed;
    // 只补「缺口减掉 60 分钟容差」的部分
    const need = remaining - tol;
    if (need < input.minChunk) continue;

    const quiet = quietWindowsFor(db, d);
    const busy: Array<[number, number]> = [
      ...busyIntervalsOf(occs, d),
      ...dayBlocks.map((a) => [toMin(a.start), toMin(a.end)] as [number, number]),
      ...quiet.map((q) => [q.startMin, q.endMin] as [number, number]),
    ];
    const tasks = tasksForDay(db, occs, d, remaining, {
      allow: input.allow,
      names: input.names,
      minChunk: input.minChunk,
    });
    if (tasks.length === 0) continue;

    let left = need;
    for (const [gs, ge] of gapSegments(busy, input.minChunk)) {
      let cursor = gs;
      while (left >= input.minChunk && cursor + input.minChunk <= ge) {
        const idx = pickTask(tasks, cursor, ge, input.minChunk);
        if (idx < 0) break;
        const task = tasks[idx]!;
        cursor = Math.max(cursor, task.earliest ?? 0);
        const room = Math.min(ge - cursor, input.maxChunk, task.minutes, left);
        if (room < input.minChunk) break;
        out.push({
          date: d,
          start: toTime(cursor),
          end: toTime(cursor + room),
          minutes: room,
          course_code: task.course_code,
          kind: task.kind,
          task: task.label,
          source_kind: "none",
          source_ref: "",
          reason: "模型没排满，自动补齐",
          todo_id: null,
        });
        task.minutes -= room;
        left -= room;
        cursor += room + breakMin;
      }
      if (left < input.minChunk) break;
    }
  }
  return out;
}

/** 本机今天（与 server 的 localToday 同口径，避免 UTC 差一天） */
function localToday(): string {
  const d = new Date();
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

export type PlanProposer = (context: string) => Promise<ProposedBlock[]>;

async function defaultProposer(context: string): Promise<ProposedBlock[]> {
  // 用 extract 角色（flash）而不是 reason：这是个"按给定事实生成 JSON 方案"的任务，
  // 硬约束由代码校验，不需要最强推理；实测 reason 模型排一周要 90 秒以上，没法用。
  const cfg = getLlmConfig("extract");
  const res = await llm("extract").chat.completions.create(
    {
      model: cfg.model,
      messages: [
        { role: "system", content: SYSTEM },
        { role: "user", content: context },
      ],
      // 一周 7 天 × 每天最多 2 块，JSON 很容易超过 1500 token；
      // 给少了会被截断成半截 JSON（实测第 3528 字符就断了），整份白扔。
      max_tokens: 3000,
      temperature: 0.3,
      response_format: { type: "json_object" },
    },
    // 单次最多等 60 秒，且不重试（默认 maxRetries:4 会把超时放大成 5 倍）
    { timeout: 60_000, maxRetries: 0 },
  );
  const raw = res.choices[0]?.message?.content ?? "{}";
  return parseProposal(raw);
}

/** 去掉 ```json 围栏并截取第一个 JSON 对象 */
function stripFence(s: string): string {
  const fenced = s.match(/```(?:json)?\s*([\s\S]*?)```/);
  const body = (fenced?.[1] ?? s).trim();
  const start = body.indexOf("{");
  const end = body.lastIndexOf("}");
  if (start >= 0 && end > start) return body.slice(start, end + 1);
  return body;
}

/**
 * 解析模型给的方案。
 * 实测 DeepSeek 常把科目写成 `subject`（中文课名）而不是 `course_code`，
 * 也可能套 ```json 围栏 —— 两者都要能吃下，不能因为字段名不同就整份丢掉。
 */
/**
 * 从**被截断的** JSON 里尽量把完整的块捞出来。
 * 模型常因为 max_tokens 把数组写到一半就断，整份丢弃太浪费——
 * 已经完整的对象是能用的（合法性后面还有代码校验兜着）。
 */
export function salvageObjects(raw: string): unknown[] {
  const text = stripFence(raw);
  const start = text.indexOf("["); // 第一个数组就是 plan
  if (start < 0) return [];
  const out: unknown[] = [];
  let depth = 0;
  let inStr = false;
  let esc = false;
  let objStart = -1;
  for (let i = start; i < text.length; i++) {
    const ch = text[i]!;
    if (inStr) {
      if (esc) esc = false;
      else if (ch === "\\") esc = true;
      else if (ch === '"') inStr = false;
      continue;
    }
    if (ch === '"') inStr = true;
    else if (ch === "{") {
      if (depth === 0) objStart = i;
      depth++;
    } else if (ch === "}") {
      depth--;
      if (depth === 0 && objStart >= 0) {
        try {
          out.push(JSON.parse(text.slice(objStart, i + 1)));
        } catch {
          /* 这个对象本身坏了，跳过 */
        }
        objStart = -1;
      }
    }
  }
  return out;
}

export function parseProposal(raw: string): ProposedBlock[] {
  let list: unknown[] = [];
  try {
    const parsed: unknown = JSON.parse(stripFence(raw));
    // 模型不一定用 plan 这个键：数组、schedule、blocks、日程 都见过
    if (Array.isArray(parsed)) list = parsed;
    else if (parsed && typeof parsed === "object") {
      const o = parsed as Record<string, unknown>;
      for (const key of ["plan", "schedule", "blocks", "日程", "items"]) {
        if (Array.isArray(o[key])) {
          list = o[key] as unknown[];
          break;
        }
      }
    }
  } catch {
    // 截断了：从半截 JSON 里捞完整的对象
    list = salvageObjects(raw);
    if (list.length > 0) {
      console.error(`[plan] JSON 被截断，已从残片里救回 ${list.length} 个块`);
    }
  }
  if (list.length === 0) {
    console.error(`[plan] 方案为空：raw=${raw.slice(0, 160)}`);
    return [];
  }
  return list.map((item) => {
    const o = item as Record<string, unknown>;
    const subject = typeof o.subject === "string" ? o.subject : "";
    const code =
      typeof o.course_code === "string"
        ? o.course_code
        : subject && /^[A-Za-z][A-Za-z0-9_-]{1,15}$/.test(subject)
          ? subject.toUpperCase()
          : null;
    return proposedBlockSchema.parse({
      ...o,
      course_code: code,
      task: typeof o.task === "string" && o.task.trim() ? o.task : subject,
    });
  });
}

let proposer: PlanProposer = defaultProposer;

/** 测试注入：不联网也能验证"模型给坏块 → 被拒 + 原因" */
export function setPlanProposer(fn: PlanProposer): void {
  proposer = fn;
}

/** 测试收尾：恢复真实模型调用（避免注入的空函数留在进程里） */
export function resetPlanProposer(): void {
  proposer = defaultProposer;
}

export interface LlmPlanResult {
  /** 通过硬约束的块（可直接展示/保存） */
  blocks: AcceptedBlock[];
  /** 被拒的块与原因，必须原样告诉用户 */
  dropped: RejectedBlock[];
  /** 模型是否给了方案（false = 调用失败或格式不对，调用方应回退规则版） */
  ok: boolean;
  model: string;
  /** 本次排期读到的未完成 Todo 数（0 = 没有 Todo，或全做完了） */
  todoCount: number;
  /** 排进了方案、但总时长不够覆盖预计耗时的 Todo（要提示用户） */
  todoShortfall: TodoShortfall[];
}

/** 让模型排一版，再用代码校验 */
export async function proposePlanWithLlm(
  db: DatabaseSync,
  input: BuildContextInput,
): Promise<LlmPlanResult> {
  const { text, todoCount } = buildPlanContext(db, input);

  /** 单次调用最多等 100 秒；SDK 的默认重试会放大超时，这里只等这一轮 */
  const ask = async (ctx: string): Promise<ProposedBlock[]> => {
    try {
      return await Promise.race([
        proposer(ctx),
        new Promise<ProposedBlock[]>((resolve) => {
          const t = setTimeout(() => {
            console.error("[plan] 模型排期超时（100s），回退规则版");
            resolve([]);
          }, 100_000);
          // 不让这个定时器拖住进程
          t.unref?.();
        }),
      ]);
    } catch (e) {
      console.error(`[plan] 模型排期失败，回退规则版：${(e as Error).message}`);
      return [];
    }
  };

  let proposed = await ask(text);

  const caps = listCapacity(db);
  const weekCap =
    caps.find((c) => c.period === "week" && c.metric === "study_minutes" && c.max_value != null)
      ?.max_value ?? null;
  const opts: PlanGuardOptions = {
    from: input.from,
    to: input.to,
    perDayMinutes: input.perDayMinutes,
    minChunk: input.minChunk,
    maxChunk: input.maxChunk,
    weekCap,
  };

  let guard = validateProposal(db, proposed, opts);

  /**
   * Todo 块被拒时给模型一次"带着原因重排"的机会。
   *
   * 实测：模型会把 12-05 截止的任务排在 12-05 当天，被代码拒掉后它自己不会知道。
   * 只把拒绝原因回灌一次，让它改到截止日之前；仍然不动就按拒绝结果如实返回。
   * 这仍是"模型出方案 + 代码校验"，没有回退成规则版。
   */
  const todoRejects = guard.rejected.filter((r) => r.block.todo_id != null);
  if (todoRejects.length > 0 && proposed.length > 0) {
    const feedback = todoRejects
      .slice(0, 8)
      .map((r) => `- ${r.block.date} ${r.block.start}-${r.block.end}「${r.block.task}」：${r.why}`)
      .join("\n");
    console.error(`[plan] Todo 块被拒 ${todoRejects.length} 条，回灌原因重排一次`);
    const second = await ask(
      `${text}\n\n【上一版方案被代码拒绝的块（必须改掉）】\n${feedback}\n\n` +
        "请重新输出**完整** plan：所有 Todo 块必须严格早于截止日、落在期望时段内；" +
        "当天时间不够就先删复习/网课块，优先保证 Todo。不要只输出修改的部分。",
    );
    if (second.length > 0) {
      const g2 = validateProposal(db, second, opts);
      /** 比较两版：先看 Todo 总时长，再看有效块数，避免"改完更差" */
      const score = (g: GuardResult): number =>
        g.accepted.filter((b) => b.todo_id != null).reduce((s, b) => s + b.minutes, 0) * 10 +
        g.accepted.length;
      if (score(g2) > score(guard)) {
        proposed = second;
        guard = g2;
      }
    }
  }

  return {
    blocks: guard.accepted,
    dropped: guard.rejected,
    ok: proposed.length > 0,
    // 排期用的是 extract 角色（快），别把 reason 的模型名报出去误导排查
    model: getLlmConfig("extract").model,
    todoCount,
    todoShortfall: guard.todoShortfall,
  };
}
