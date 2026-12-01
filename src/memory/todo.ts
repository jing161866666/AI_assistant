import type { DatabaseSync } from "node:sqlite";
import { z } from "zod";
import { llm } from "../llm/client.js";
import { getLlmConfig } from "../llm/models.js";

/**
 * Todo 任务清单。
 *
 * 分工（AGENTS.md 〇、一）：
 *  - 从截图/文字里认出「任务名 / 具体要求 / 截止时间」属于**判断**，交给模型；
 *  - 日期格式、截止时间必填、预计耗时必填、能不能勾完成，属于**代码校验**。
 *
 * 模型不猜截止时间：原文没有明确日期就返回 null，由前端要求用户补填。
 * 预计耗时一律由用户填写（模型不给），避免"帮你估个 30 分钟"变成事实。
 */

export interface TodoRow {
  id: number;
  course_code: string | null;
  title: string;
  detail: string | null;
  due_date: string;
  est_minutes: number;
  /** 期望完成的时段：any / morning / afternoon / evening / HH:MM-HH:MM */
  prefer_window: string;
  done: number;
  done_at: string | null;
  source: string;
  artifact_id: number | null;
  created_at: string;
  updated_at: string;
}

export interface TodoInput {
  course_code?: string | null;
  title: string;
  detail?: string | null;
  due_date: string;
  est_minutes: number;
  /** 期望时段；不传 = any（任意时段） */
  prefer_window?: string | null;
  source?: "manual" | "image";
  artifact_id?: number | null;
}

export const TODO_MIN_MINUTES = 5;
export const TODO_MAX_MINUTES = 24 * 60;

/** YYYY-MM-DD 且必须是真实存在的日期（2026-02-30 不算） */
export function isValidDate(s: string): boolean {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(s)) return false;
  const [y, m, d] = s.split("-").map(Number) as [number, number, number];
  const dt = new Date(Date.UTC(y, m - 1, d));
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d;
}

function requireDate(s: string | null | undefined): string {
  const v = String(s ?? "").trim();
  if (!v) throw new Error("截止时间必填：识别不到就自己填一个（YYYY-MM-DD）");
  if (!isValidDate(v)) throw new Error(`截止时间格式不对（要 YYYY-MM-DD，收到 ${v}）`);
  return v;
}

function requireMinutes(n: unknown): number {
  const v = Number(n);
  if (!Number.isFinite(v)) throw new Error("预计耗时必填：填一个大概要多少分钟");
  const r = Math.round(v);
  if (r < TODO_MIN_MINUTES || r > TODO_MAX_MINUTES) {
    throw new Error(`预计耗时要在 ${TODO_MIN_MINUTES}~${TODO_MAX_MINUTES} 分钟之间`);
  }
  return r;
}

function requireTitle(s: string | null | undefined): string {
  const v = String(s ?? "").trim();
  if (!v) throw new Error("任务名不能为空");
  if (v.length > 80) throw new Error("任务名最多 80 字，具体要求写进 detail");
  return v;
}

/** 期望时段的固定区间（分钟）；any 返回 null = 不限 */
export const PREFER_WINDOWS: Array<{ key: string; label: string; start: number; end: number }> = [
  { key: "any", label: "任意时段", start: 0, end: 24 * 60 },
  { key: "morning", label: "上午 06:00-12:00", start: 6 * 60, end: 12 * 60 },
  { key: "afternoon", label: "下午 12:00-18:00", start: 12 * 60, end: 18 * 60 },
  { key: "evening", label: "晚上 18:00-24:00", start: 18 * 60, end: 24 * 60 },
];

const toMin = (t: string): number => {
  const [h, m] = t.split(":").map(Number);
  return (h ?? 0) * 60 + (m ?? 0);
};

/**
 * 期望时段规范化：
 *  - any / morning / afternoon / evening
 *  - 自定义 HH:MM-HH:MM（必须 start < end）
 * 空值按 any。其它一律报错，避免模型/用户塞进无法执行的自然语言。
 */
export function normalizePreferWindow(raw: unknown): string {
  const v = String(raw ?? "")
    .trim()
    .toLowerCase();
  if (!v || v === "any") return "any";
  if (PREFER_WINDOWS.some((w) => w.key === v)) return v;
  const m = /^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$/.exec(v);
  if (!m) throw new Error("期望时段只能是 any/morning/afternoon/evening 或 HH:MM-HH:MM");
  const s = toMin(`${m[1]}:${m[2]}`);
  const e = toMin(`${m[3]}:${m[4]}`);
  if (s >= e) throw new Error("期望时段的开始时间要早于结束时间");
  return v;
}

/** 期望时段的 [start,end) 分钟区间；any 返回 null */
export function preferWindowRange(window: string): { start: number; end: number } | null {
  const w = PREFER_WINDOWS.find((x) => x.key === window);
  if (w) return w.key === "any" ? null : { start: w.start, end: w.end };
  const m = /^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$/.exec(window);
  if (!m) return null;
  return { start: toMin(`${m[1]}:${m[2]}`), end: toMin(`${m[3]}:${m[4]}`) };
}

/** 给界面/提示词看的中文标签 */
export function preferWindowLabel(window: string): string {
  return PREFER_WINDOWS.find((x) => x.key === window)?.label ?? `自定义 ${window}`;
}

function logEvent(db: DatabaseSync, type: string, id: number, payload: unknown): void {
  db.prepare("INSERT INTO event (type, ref_type, ref_id, payload) VALUES (?,?,?,?)").run(
    type,
    "todo",
    id,
    JSON.stringify(payload),
  );
}

export function createTodo(db: DatabaseSync, input: TodoInput): number {
  const title = requireTitle(input.title);
  const due = requireDate(input.due_date);
  const est = requireMinutes(input.est_minutes);
  const prefer = normalizePreferWindow(input.prefer_window);
  const r = db
    .prepare(
      `INSERT INTO todo (course_code, title, detail, due_date, est_minutes, prefer_window, source, artifact_id)
       VALUES (?,?,?,?,?,?,?,?)`,
    )
    .run(
      input.course_code ?? null,
      title,
      input.detail?.trim() ? input.detail.trim().slice(0, 2000) : null,
      due,
      est,
      prefer,
      input.source ?? "manual",
      input.artifact_id ?? null,
    );
  const id = Number(r.lastInsertRowid);
  logEvent(db, "todo_created", id, {
    title,
    due,
    est,
    prefer,
    course: input.course_code ?? null,
  });
  return id;
}

export interface TodoPatch {
  course_code?: string | null;
  title?: string;
  detail?: string | null;
  due_date?: string;
  est_minutes?: number;
  prefer_window?: string | null;
  done?: boolean;
}

export function updateTodo(db: DatabaseSync, id: number, patch: TodoPatch): TodoRow {
  const cur = getTodo(db, id);
  if (!cur) throw new Error("任务不存在");
  const title = patch.title === undefined ? cur.title : requireTitle(patch.title);
  const due = patch.due_date === undefined ? cur.due_date : requireDate(patch.due_date);
  const est = patch.est_minutes === undefined ? cur.est_minutes : requireMinutes(patch.est_minutes);
  const detail =
    patch.detail === undefined
      ? cur.detail
      : patch.detail?.trim()
        ? patch.detail.trim().slice(0, 2000)
        : null;
  const course = patch.course_code === undefined ? cur.course_code : patch.course_code;
  const prefer =
    patch.prefer_window === undefined
      ? cur.prefer_window
      : normalizePreferWindow(patch.prefer_window);
  const done = patch.done === undefined ? cur.done : patch.done ? 1 : 0;
  const doneAt = done ? (cur.done_at ?? new Date().toISOString()) : null;

  db.prepare(
    `UPDATE todo SET course_code=?, title=?, detail=?, due_date=?, est_minutes=?,
       prefer_window=?, done=?, done_at=?, updated_at=datetime('now') WHERE id=?`,
  ).run(course, title, detail, due, est, prefer, done, doneAt, id);

  if (done !== cur.done) {
    logEvent(db, done ? "todo_done" : "todo_reopen", id, { title });
  } else {
    logEvent(db, "todo_updated", id, { title, due, est, prefer });
  }
  return getTodo(db, id)!;
}

export function setTodoDone(db: DatabaseSync, id: number, done: boolean): TodoRow {
  return updateTodo(db, id, { done });
}

export function deleteTodo(db: DatabaseSync, id: number): boolean {
  const cur = getTodo(db, id);
  if (!cur) return false;
  db.prepare("DELETE FROM todo WHERE id = ?").run(id);
  logEvent(db, "todo_deleted", id, { title: cur.title });
  return true;
}

export function getTodo(db: DatabaseSync, id: number): TodoRow | undefined {
  return db.prepare("SELECT * FROM todo WHERE id = ?").get(id) as TodoRow | undefined;
}

export function listTodos(
  db: DatabaseSync,
  opts: { course?: string | null; includeDone?: boolean } = {},
): TodoRow[] {
  const where: string[] = [];
  const args: Array<string | number> = [];
  if (!opts.includeDone) where.push("done = 0");
  if (opts.course) {
    where.push("(course_code = ? OR course_code IS NULL)");
    args.push(opts.course.toUpperCase());
  }
  const sql = `SELECT * FROM todo${where.length ? ` WHERE ${where.join(" AND ")}` : ""}
               ORDER BY done ASC, due_date ASC, id ASC`;
  return db.prepare(sql).all(...args) as unknown as TodoRow[];
}

/**
 * 给排期用的未完成 Todo：按截止日从早到晚，最多 20 条。
 * 超过 20 条时只取最近的，但把总数说出来，让模型知道还有更多。
 */
export function todoPlanLines(
  db: DatabaseSync,
  today: string,
  limit = 20,
): { lines: string[]; count: number; total: number; rows: TodoRow[] } {
  const total = Number(
    (db.prepare("SELECT COUNT(*) AS c FROM todo WHERE done = 0").get() as { c: number }).c,
  );
  const rows = db
    .prepare("SELECT * FROM todo WHERE done = 0 ORDER BY due_date ASC, id ASC LIMIT ?")
    .all(limit) as unknown as TodoRow[];
  const lines = rows.map((t) => {
    const late = t.due_date < today ? " · ⚠已过期" : "";
    const course = t.course_code ? `[${t.course_code}] ` : "";
    const detail = t.detail ? `（要求：${t.detail.replace(/\s+/g, " ").slice(0, 120)}）` : "";
    const prefer =
      t.prefer_window !== "any" ? ` · 期望时段 ${preferWindowLabel(t.prefer_window)}` : "";
    return `- [#${t.id}] ${t.due_date} 截止${prefer} · 预计 ${t.est_minutes} 分钟${late} · ${course}${t.title}${detail}`;
  });
  return { lines, count: rows.length, total, rows };
}

/** 让模型从一段文字里认任务。只认原文，不猜截止时间。 */
export const todoDraftSchema = z.object({
  title: z.string().max(80).catch(""),
  detail: z.string().max(600).nullable().catch(null),
  due_date: z
    .string()
    .regex(/^\d{4}-\d{2}-\d{2}$/)
    .nullable()
    .catch(null),
  course: z.string().max(40).nullable().catch(null),
});
const todoDraftListSchema = z.object({
  todos: z.array(todoDraftSchema).max(20).catch([]),
});
export type TodoDraft = z.infer<typeof todoDraftSchema>;

const EXTRACT_SYSTEM = `你在把一张任务截图/一段任务文字整理成 Todo 草稿。只输出 JSON。

规则：
1. 一个独立任务一条，不要把同一任务的子步骤拆成多条。
2. title 用原文里的任务名（如「实验报告」「第 5 章习题」），≤40 字。
3. detail 抄写原文里的**具体要求**（提交格式、字数、页码、题目范围等），不要自己补充；
   没有明确要求就给 null。
4. due_date 只在原文明确写了日期/时间时填，格式 YYYY-MM-DD。
   相对日期（今天/明天/下周三/本周五）按下面给的「今天」换算。
   **原文没写截止时间、或写得含糊（如「尽快」），一律给 null，禁止猜。**
5. course 只在原文明确出现课程名时填课程名，否则 null。
6. 不要输出预计耗时——那是用户自己填的。
7. 一条任务都认不出就返回 {"todos":[]}。

输出格式：
{"todos":[{"title":"第5章习题","detail":"3.1-3.5 题，周三前交","due_date":"2026-12-03","course":"数据结构"}]}`;

export interface TodoExtractResult {
  todos: TodoDraft[];
  model: string;
  ms: number;
}

export async function extractTodoDrafts(text: string, today: string): Promise<TodoExtractResult> {
  const t0 = Date.now();
  const cfg = getLlmConfig("extract");
  const body = text.trim().slice(0, 6000);
  if (body.length === 0) return { todos: [], model: cfg.model, ms: 0 };

  const r = await llm("extract").chat.completions.create({
    model: cfg.model,
    messages: [
      { role: "system", content: EXTRACT_SYSTEM },
      { role: "user", content: `今天：${today}\n\n任务材料：\n${body}` },
    ],
    max_tokens: 1200,
    temperature: 0,
    response_format: { type: "json_object" },
  });

  const raw = r.choices[0]?.message?.content ?? "{}";
  const start = raw.indexOf("{");
  const end = raw.lastIndexOf("}");
  const json = start >= 0 && end > start ? raw.slice(start, end + 1) : raw;
  let parsed: z.infer<typeof todoDraftListSchema>;
  try {
    parsed = todoDraftListSchema.parse(JSON.parse(json));
  } catch (e) {
    console.error("[todo] 结构解析失败:", (e as Error).message, raw.slice(0, 200));
    parsed = { todos: [] };
  }

  const todos = parsed.todos
    .map((t) => ({
      ...t,
      title: t.title.trim(),
      // 格式对但日期不存在（2026-02-30）也按"没识别到"处理，交给用户补
      due_date: t.due_date && isValidDate(t.due_date) ? t.due_date : null,
      detail: t.detail?.trim() ? t.detail.trim() : null,
      course: t.course?.trim() ? t.course.trim() : null,
    }))
    .filter((t) => t.title.length > 0);

  return { todos, model: cfg.model, ms: Date.now() - t0 };
}

/** 模型给的课程名 → 已登记科目代码；对不上返回 null（未归类，允许） */
export function resolveCourseByName(db: DatabaseSync, name: string | null): string | null {
  const want = (name ?? "").trim().toLowerCase();
  if (!want) return null;
  const subs = db
    .prepare("SELECT course_code, course_name FROM subject")
    .all() as unknown as Array<{
    course_code: string;
    course_name: string;
  }>;
  const norm = (s: string): string =>
    s
      .toLowerCase()
      .replace(/[（(].*?[)）]/g, "")
      .replace(/\s+/g, "");
  const w = norm(want);
  for (const s of subs) {
    if (s.course_code.toLowerCase() === want) return s.course_code;
    const n = norm(s.course_name);
    if (n && (n === w || n.includes(w) || w.includes(n))) return s.course_code;
  }
  return null;
}
