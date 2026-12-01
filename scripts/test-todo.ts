import "dotenv/config";
import assert from "node:assert/strict";

/**
 * Todo 任务清单自测（不调模型）。
 *
 * 覆盖：
 *   1) 截止时间、预计耗时必填，非法日期/越界耗时被拒
 *   2) 增删改、勾完成/取消完成、未完成过滤
 *   3) 排期上下文一定会读到未完成 Todo，并排除已完成的
 *   4) 事件留痕（event 是唯一事实来源）
 */

process.env.DB_PATH = `./data/test-todo-${process.pid}.db`;

const { getLearnerDb, closeLearnerDb } = await import("../src/db/index.js");
const {
  createTodo,
  deleteTodo,
  getTodo,
  isValidDate,
  listTodos,
  normalizePreferWindow,
  preferWindowRange,
  resolveCourseByName,
  setTodoDone,
  todoPlanLines,
  updateTodo,
} = await import("../src/memory/todo.js");
const {
  buildPlanContext,
  proposePlanWithLlm,
  resetPlanProposer,
  setPlanProposer,
  validateProposal,
} = await import("../src/schedule/plan-llm.js");

const db = getLearnerDb();
db.prepare(
  "INSERT INTO term (name, start_date, total_weeks, is_active) VALUES ('test-term','2026-09-07',16,1)",
).run();

let pass = 0;
let fail = 0;
function check(name: string, fn: () => void): void {
  try {
    fn();
    pass++;
    console.log(`  ✓ ${name}`);
  } catch (e) {
    fail++;
    console.log(`  ✗ ${name}`);
    console.log(`      ${(e as Error).message.split("\n")[0]}`);
  }
}

console.log("\n【1】字段校验：截止时间与预计耗时必填");
check("合法任务可以落库", () => {
  const id = createTodo(db, {
    title: "第 5 章习题",
    detail: "3.1-3.5 题，周三前交",
    due_date: "2026-09-16",
    est_minutes: 90,
  });
  const row = getTodo(db, id)!;
  assert.equal(row.title, "第 5 章习题");
  assert.equal(row.due_date, "2026-09-16");
  assert.equal(row.est_minutes, 90);
  assert.equal(row.done, 0);
});
check("缺截止时间被拒（模型识别不到时必须让用户补）", () => {
  assert.throws(
    () => createTodo(db, { title: "实验报告", due_date: "", est_minutes: 60 }),
    /截止时间必填/,
  );
});
check("不存在的日期被拒", () => {
  assert.equal(isValidDate("2026-02-30"), false);
  assert.throws(
    () => createTodo(db, { title: "实验报告", due_date: "2026-02-30", est_minutes: 60 }),
    /格式不对/,
  );
});
check("预计耗时必填且不能超出合理范围", () => {
  assert.throws(
    () => createTodo(db, { title: "实验报告", due_date: "2026-09-16", est_minutes: Number.NaN }),
    /预计耗时必填/,
  );
  assert.throws(
    () => createTodo(db, { title: "实验报告", due_date: "2026-09-16", est_minutes: 0 }),
    /5~1440/,
  );
});
check("任务名不能为空", () => {
  assert.throws(
    () => createTodo(db, { title: "  ", due_date: "2026-09-16", est_minutes: 30 }),
    /任务名不能为空/,
  );
});

console.log("\n【2】完成勾选与列表过滤");
const second = createTodo(db, {
  title: "实验报告",
  due_date: "2026-09-10",
  est_minutes: 120,
  course_code: "PHY2",
});
check("默认列表只返回未完成，且按截止日从早到晚", () => {
  const rows = listTodos(db);
  assert.equal(rows.length, 2);
  assert.equal(rows[0]!.due_date, "2026-09-10");
  assert.equal(rows[1]!.due_date, "2026-09-16");
});
check("勾完成后从未完成列表消失，取消完成后回来", () => {
  setTodoDone(db, second, true);
  assert.ok(!listTodos(db).some((t) => t.id === second));
  const done = listTodos(db, { includeDone: true }).find((t) => t.id === second)!;
  assert.equal(done.done, 1);
  assert.ok(done.done_at);
  setTodoDone(db, second, false);
  assert.ok(listTodos(db).some((t) => t.id === second));
});
check("改截止时间/耗时后重新校验", () => {
  const row = updateTodo(db, second, { due_date: "2026-09-12", est_minutes: 45 });
  assert.equal(row.due_date, "2026-09-12");
  assert.equal(row.est_minutes, 45);
  assert.throws(() => updateTodo(db, second, { due_date: "bad" }), /格式不对/);
});
check("删除后读不到", () => {
  assert.equal(deleteTodo(db, second), true);
  assert.equal(getTodo(db, second), undefined);
  assert.equal(deleteTodo(db, second), false);
});

console.log("\n【3】排期上下文必须读到未完成 Todo");
check("todoPlanLines 只含未完成，并标出过期", () => {
  const r = todoPlanLines(db, "2026-09-20");
  assert.equal(r.total, 1);
  assert.match(r.lines[0]!, /2026-09-16 截止/);
  assert.match(r.lines[0]!, /⚠已过期/);
});
check("buildPlanContext 里有【未完成 Todo】段和任务标题", () => {
  const ctx = buildPlanContext(db, {
    from: "2026-09-07",
    to: "2026-09-13",
    perDayMinutes: 120,
    profileText: "",
    minChunk: 25,
    maxChunk: 60,
  });
  assert.equal(ctx.todoCount, 1);
  assert.match(ctx.text, /【未完成 Todo/);
  assert.match(ctx.text, /第 5 章习题/);
  assert.match(ctx.text, /预计 90 分钟/);
});
check("全部完成后，排期上下文明确写「暂无」", () => {
  const id = listTodos(db)[0]!.id;
  setTodoDone(db, id, true);
  const ctx = buildPlanContext(db, {
    from: "2026-09-07",
    to: "2026-09-13",
    perDayMinutes: 120,
    profileText: "",
    minChunk: 25,
    maxChunk: 60,
  });
  assert.equal(ctx.todoCount, 0);
  assert.match(ctx.text, /【未完成 Todo】暂无/);
  assert.ok(!/第 5 章习题/.test(ctx.text), "已完成任务不该出现在排期上下文里");
});

console.log("\n【4】课程名 → 科目代码");
check("模型给的课程名能对到已登记科目，对不上则未归类", () => {
  db.prepare(
    "INSERT INTO subject (course_code, course_name) VALUES ('PHY2','大学物理(B)II')",
  ).run();
  assert.equal(resolveCourseByName(db, "大学物理(B)II"), "PHY2");
  assert.equal(resolveCourseByName(db, "大学物理"), "PHY2");
  assert.equal(resolveCourseByName(db, "不存在的课"), null);
  assert.equal(resolveCourseByName(db, null), null);
});

console.log("\n【5】期望时段 + 截止日之前完成（代码硬校验）");
check("期望时段规范化：预设 / 自定义 / 非法被拒", () => {
  assert.equal(normalizePreferWindow("evening"), "evening");
  assert.equal(normalizePreferWindow(""), "any");
  assert.equal(normalizePreferWindow("09:00-11:30"), "09:00-11:30");
  assert.throws(() => normalizePreferWindow("晚上"), /期望时段/);
  assert.throws(() => normalizePreferWindow("11:00-09:00"), /早于/);
  assert.deepEqual(preferWindowRange("evening"), { start: 1080, end: 1440 });
  assert.equal(preferWindowRange("any"), null);
});

const strictTodo = createTodo(db, {
  title: "实验报告",
  due_date: "2026-09-10",
  est_minutes: 120,
  prefer_window: "evening",
});
const opts = {
  from: "2026-09-07",
  to: "2026-09-13",
  perDayMinutes: 240,
  minChunk: 25,
  maxChunk: 60,
  weekCap: null,
};
const blk = (b: Record<string, unknown>) => ({
  date: "2026-09-09",
  start: "19:00",
  end: "20:00",
  course_code: null,
  kind: "practice" as const,
  task: "实验报告",
  source_kind: "none" as const,
  source_ref: "",
  reason: "",
  todo_id: strictTodo,
  ...b,
});

check("排进非期望时段被拒（期望晚上，排到上午）", () => {
  const r = validateProposal(db, [blk({ start: "09:00", end: "10:00" })], opts);
  assert.equal(r.accepted.length, 0);
  assert.match(r.rejected[0]!.why, /期望在 晚上/);
});
check("排进期望时段可以通过，且保留 todo_id", () => {
  const r = validateProposal(db, [blk({})], opts);
  assert.equal(r.accepted.length, 1);
  assert.equal(r.accepted[0]!.todo_id, strictTodo);
});
check("排在截止日当天被拒（必须提前完成）", () => {
  const r = validateProposal(db, [blk({ date: "2026-09-10" })], opts);
  assert.equal(r.accepted.length, 0);
  assert.match(r.rejected[0]!.why, /截止日之前/);
});
check("引用不存在的 Todo 被拒", () => {
  const r = validateProposal(db, [blk({ todo_id: 9999 })], opts);
  assert.equal(r.accepted.length, 0);
  assert.match(r.rejected[0]!.why, /没有 #9999/);
});
check("只排了 60 分钟但需要 120：报「未排满」，不假装完成", () => {
  const r = validateProposal(db, [blk({})], opts);
  assert.equal(r.todoShortfall.length, 1);
  assert.equal(r.todoShortfall[0]!.planned, 60);
  assert.equal(r.todoShortfall[0]!.needed, 120);
});
check("完全没排进方案也要报「未排满」（planned=0）", () => {
  const r = validateProposal(db, [], opts);
  assert.equal(r.todoShortfall.length, 1);
  assert.equal(r.todoShortfall[0]!.planned, 0);
  assert.match(r.todoShortfall[0]!.title, /实验报告/);
});
check("超长 Todo 块由代码切成相邻两块，不整块丢掉", () => {
  const r = validateProposal(db, [blk({ start: "18:00", end: "19:30" })], opts);
  assert.equal(r.accepted.length, 2);
  assert.equal(
    r.accepted.reduce((s, b) => s + b.minutes, 0),
    90,
  );
  assert.equal(r.todoShortfall[0]!.planned, 90);
  assert.equal(r.accepted[0]!.end, r.accepted[1]!.start, "切出来的两块必须首尾相接");
});
check("排期上下文把「截止前可用空档」算给模型", () => {
  const ctx = buildPlanContext(db, {
    from: "2026-09-07",
    to: "2026-09-13",
    perDayMinutes: 120,
    profileText: "",
    minChunk: 25,
    maxChunk: 60,
  });
  assert.match(ctx.text, /截止前可用空档/);
  assert.match(ctx.text, /#\d+ 实验报告：截止 2026-09-10，期望 晚上/);
  assert.match(ctx.text, /需要 120 分钟/);
});

/**
 * 模型第一次把任务排到截止日当天 → 代码拒绝并回灌原因；
 * 第二次它改到截止日前 → 采用第二版。这条验证"回灌重排"真的生效。
 */
await (async () => {
  let nth = 0;
  setPlanProposer(async () => {
    nth++;
    if (nth === 1) return [blk({ date: "2026-09-10" })];
    return [blk({ date: "2026-09-08" }), blk({ date: "2026-09-09" })];
  });
  try {
    const r = await proposePlanWithLlm(db, {
      from: "2026-09-07",
      to: "2026-09-13",
      perDayMinutes: 240,
      profileText: "",
      minChunk: 25,
      maxChunk: 60,
    });
    assert.equal(nth, 2, "第一次被拒后应该重排一次");
    assert.equal(r.blocks.length, 2);
    assert.equal(r.todoShortfall.length, 0);
    assert.ok(r.blocks.every((b) => b.date < "2026-09-10"));
    pass++;
    console.log("  ✓ 截止日当天被拒后，模型带原因重排并提前完成");
  } catch (e) {
    fail++;
    console.log("  ✗ 截止日当天被拒后，模型带原因重排并提前完成");
    console.log(`      ${(e as Error).message.split("\n")[0]}`);
  } finally {
    resetPlanProposer();
  }
})();

check("每次变更都写了 event", () => {
  const types = (
    db.prepare("SELECT type FROM event WHERE ref_type='todo'").all() as Array<{ type: string }>
  ).map((r) => r.type);
  for (const t of ["todo_created", "todo_updated", "todo_done", "todo_reopen", "todo_deleted"]) {
    assert.ok(types.includes(t), `缺少事件 ${t}`);
  }
});

closeLearnerDb();
for (const s of ["", "-wal", "-shm"]) {
  try {
    (await import("node:fs")).rmSync(`${process.env.DB_PATH}${s}`, { force: true });
  } catch {
    /* ignore */
  }
}

setTimeout(() => {
  console.log(`\n通过 ${pass} / 失败 ${fail}`);
  if (fail > 0) process.exit(1);
}, 100);
