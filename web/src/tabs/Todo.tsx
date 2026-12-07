import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api.ts";
import ImageInput from "../components/ImageInput.tsx";
import type { CourseInfo, Todo, TodoDraft, TodoStats } from "../types.ts";

/**
 * 「任务清单」页。
 *
 * 任务不是日程：先记「要交什么、什么时候交、大概要多久」，
 * 每周排期时模型再读未完成清单决定放到哪个空档（见 src/schedule/plan-llm.ts）。
 */
interface DraftRow extends TodoDraft {
  /** 用户补填的截止日期（模型识别不到时为空，必须填） */
  due: string;
  /** 用户填写的预计耗时（分钟，字符串便于输入） */
  est: string;
  /** 期望时段：any/morning/afternoon/evening/custom */
  prefer: string;
  /** 自定义时段的起止 */
  pStart: string;
  pEnd: string;
  /** 是否来自截图：落库时记 source=image，并挂上原图 artifact */
  fromImage: boolean;
}

/** 期望时段的选项（自定义走 HH:MM-HH:MM） */
const PREFER_OPTIONS = [
  { key: "any", label: "任意时段" },
  { key: "morning", label: "上午 06:00-12:00" },
  { key: "afternoon", label: "下午 12:00-18:00" },
  { key: "evening", label: "晚上 18:00-24:00" },
  { key: "custom", label: "自定义时段…" },
] as const;

/** 已有任务的时段展示（自定义原样显示） */
function preferLabel(w: string): string {
  return PREFER_OPTIONS.find((o) => o.key === w)?.label ?? `自定义 ${w}`;
}

export default function TodoTab() {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const [adding, setAdding] = useState(false);
  const [entryMode, setEntryMode] = useState<"manual" | "extract">("manual");
  const openAdd = (): void => {
    setErr(null);
    setNotice(null);
    setAdding(true);
    dialogRef.current?.showModal();
  };
  const closeAdd = (): void => {
    dialogRef.current?.close();
    setAdding(false);
  };
  const manualDraft = (): void => {
    setDrafts([
      {
        title: "",
        detail: "",
        course: null,
        course_code: courseFilter || null,
        due_date: null,
        due: today,
        est: "30",
        prefer: "any",
        pStart: "19:00",
        pEnd: "21:00",
        fromImage: false,
      },
    ]);
  };
  const [todos, setTodos] = useState<Todo[]>([]);
  const [stats, setStats] = useState<TodoStats>({ total: 0, unfinished: 0, done: 0, overdue: 0 });
  const [today, setToday] = useState("");
  const [courses, setCourses] = useState<CourseInfo[]>([]);
  const [includeDone, setIncludeDone] = useState(false);
  const [courseFilter, setCourseFilter] = useState("");
  const [text, setText] = useState("");
  const [images, setImages] = useState<string[]>([]);
  const [drafts, setDrafts] = useState<DraftRow[]>([]);
  const [artifactId, setArtifactId] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(async (): Promise<void> => {
    try {
      const r = await api.todos({
        course: courseFilter || undefined,
        includeDone,
      });
      setTodos(r.todos);
      setStats(r.stats);
      setToday(r.today);
    } catch (e) {
      setErr((e as Error).message);
    }
  }, [courseFilter, includeDone]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    void api
      .courses()
      .then((r) => setCourses((r.courses ?? []).filter((c) => c.active)))
      .catch(() => undefined);
  }, []);

  const extract = async (): Promise<void> => {
    setBusy(true);
    setErr(null);
    setNotice(null);
    setDrafts([]);
    setArtifactId(null);
    try {
      const body = text.trim() ? { text: text.trim() } : { image: images[0] };
      if (!body.text && !body.image) {
        setErr("先粘贴任务截图，或把任务文字贴进来");
        return;
      }
      const r = await api.extractTodos(body);
      const rows: DraftRow[] = r.todos.map((t) => ({
        ...t,
        due: t.due_date ?? "",
        est: "",
        prefer: "any",
        pStart: "19:00",
        pEnd: "21:00",
        fromImage: Boolean(body.image),
      }));
      setDrafts(rows);
      setArtifactId(r.artifactId);
      if (rows.length === 0) {
        setNotice("没认出任务。可以换一张更清晰的截图，或直接把任务文字贴进来。");
        return;
      }
      const missing = rows.filter((d) => !d.due).length;
      setNotice(
        `认出 ${rows.length} 条任务。` +
          (missing > 0
            ? `其中 ${missing} 条没识别到截止时间：必须补填后才能保存。`
            : "截止时间都识别到了，填好预计耗时就能保存。"),
      );
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const patchDraft = (i: number, p: Partial<DraftRow>): void => {
    setDrafts((list) => list.map((d, idx) => (idx === i ? { ...d, ...p } : d)));
  };

  const saveDraft = async (i: number): Promise<void> => {
    const d = drafts[i];
    if (!d) return;
    if (!d.title.trim()) {
      setErr("请输入任务名称");
      return;
    }
    if (!d.due) {
      setErr("这条任务缺截止时间：先填一个日期再保存");
      return;
    }
    if (!d.est.trim() || Number(d.est) <= 0) {
      setErr("预计耗时必填：填一个大概要多少分钟");
      return;
    }
    const preferWindow =
      d.prefer === "custom" ? `${d.pStart}-${d.pEnd}` : d.prefer === "" ? "any" : d.prefer;
    if (d.prefer === "custom" && d.pStart >= d.pEnd) {
      setErr("自定义时段的开始时间要早于结束时间");
      return;
    }
    setBusy(true);
    setErr(null);
    try {
      await api.createTodo({
        title: d.title,
        detail: d.detail,
        dueDate: d.due,
        estMinutes: Number(d.est),
        preferWindow,
        course: d.course_code ?? null,
        source: d.fromImage ? "image" : "manual",
        artifactId: d.fromImage ? artifactId : null,
      });
      setDrafts((list) => list.filter((_, idx) => idx !== i));
      setNotice("已添加");
      if (drafts.length === 1) closeAdd();
      await load();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const toggle = async (t: Todo): Promise<void> => {
    setErr(null);
    try {
      await api.setTodoDone(t.id, t.done === 0);
      await load();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  const remove = async (t: Todo): Promise<void> => {
    if (!window.confirm(`删除任务「${t.title}」？删除后不能恢复。`)) return;
    setErr(null);
    try {
      await api.deleteTodo(t.id);
      await load();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  return (
    <div className="page reminders-page">
      <section className="panel">
        <div className="row between">
          <h2>任务清单</h2>
          <button
            type="button"
            className="primary reminder-add"
            onClick={() => {
              setEntryMode("manual");
              manualDraft();
              openAdd();
            }}
          >
            ＋ 添加任务
          </button>
        </div>

        <div className="reminder-summary">
          <span>
            未完成 <b>{stats.unfinished}</b>
          </span>
          <span>
            已完成 <b>{stats.done}</b>
          </span>
          {stats.overdue > 0 && (
            <span className="overdue">
              已逾期 <b>{stats.overdue}</b>
            </span>
          )}
        </div>
        <div className="chips">
          <label className="inline">
            <span>科目</span>
            <select value={courseFilter} onChange={(e) => setCourseFilter(e.target.value)}>
              <option value="">全部科目</option>
              {courses.map((c) => (
                <option key={c.code} value={c.code}>
                  {c.name}（{c.code}）
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className={`chip${includeDone ? " on" : ""}`}
            onClick={() => setIncludeDone((v) => !v)}
          >
            {includeDone ? "隐藏已完成" : "显示已完成"}
          </button>
        </div>

        {!adding && err && <div className="alert errbox">{err}</div>}
        {!adding && notice && (
          <span className="reminder-notice" role="status">
            {notice}
          </span>
        )}

        {todos.length === 0 && <div className="reminder-empty">暂无任务</div>}
        <ul className="reminder-list">
          {todos.map((t) => {
            const overdue = !t.done && Boolean(today) && t.due_date < today;
            const courseName = courses.find((c) => c.code === t.course_code)?.name ?? t.course_code;
            return (
              <li key={t.id} className={`reminder-item${t.done ? " completed" : ""}`}>
                <input
                  aria-label={`完成任务：${t.title}`}
                  type="checkbox"
                  checked={t.done === 1}
                  onChange={() => void toggle(t)}
                />
                <div className="reminder-content">
                  <div className="reminder-title">{t.title}</div>
                  <div className="reminder-meta">
                    <span className={overdue ? "overdue" : ""}>
                      {t.due_date.replaceAll("-", "/")}
                      {overdue ? " 已逾期" : ""}
                    </span>
                    <span>{t.est_minutes} 分钟</span>
                    {courseName && <span>{courseName}</span>}
                  </div>
                  <details className="reminder-details">
                    <summary>详情</summary>
                    {t.detail && <p>{t.detail}</p>}
                    <div className="reminder-actions">
                      <label>
                        期望时段
                        <select
                          value={
                            PREFER_OPTIONS.some((o) => o.key === t.prefer_window)
                              ? t.prefer_window
                              : "custom"
                          }
                          onChange={(e) => {
                            if (e.target.value !== "custom")
                              void api
                                .updateTodo(t.id, { preferWindow: e.target.value })
                                .then(load)
                                .catch((e) => setErr((e as Error).message));
                          }}
                        >
                          {PREFER_OPTIONS.filter((o) => o.key !== "custom").map((o) => (
                            <option key={o.key} value={o.key}>
                              {o.label}
                            </option>
                          ))}
                          {!PREFER_OPTIONS.some((o) => o.key === t.prefer_window) && (
                            <option value="custom">{preferLabel(t.prefer_window)}</option>
                          )}
                        </select>
                      </label>
                      <button
                        type="button"
                        className="reminder-delete"
                        onClick={() => void remove(t)}
                      >
                        删除任务
                      </button>
                    </div>
                  </details>
                </div>
              </li>
            );
          })}
        </ul>
      </section>

      <dialog
        ref={dialogRef}
        className="reminder-dialog"
        aria-labelledby="add-task-title"
        onClose={() => setAdding(false)}
        onCancel={(e) => {
          if (busy) e.preventDefault();
        }}
      >
        <div className="reminder-dialog-head">
          <h2 id="add-task-title">添加任务</h2>
          <button type="button" aria-label="关闭添加任务" disabled={busy} onClick={closeAdd}>
            ×
          </button>
        </div>
        <div className="reminder-entry-tabs">
          <button
            type="button"
            aria-pressed={entryMode === "manual"}
            disabled={busy}
            onClick={() => {
              setEntryMode("manual");
              if (!drafts.length) manualDraft();
            }}
          >
            手动填写
          </button>
          <button
            type="button"
            aria-pressed={entryMode === "extract"}
            disabled={busy}
            onClick={() => setEntryMode("extract")}
          >
            截图或文字识别
          </button>
        </div>
        {adding && err && (
          <div className="alert errbox" role="alert">
            {err}
          </div>
        )}
        {adding && notice && <p role="status">{notice}</p>}
        {entryMode === "extract" && (
          <>
            <ImageInput
              active={adding && entryMode === "extract"}
              kind="question"
              label="任务截图"
              onText={(t) => setText(t)}
              onImages={(urls) => setImages(urls)}
              storageKey="todo.images"
            />

            <label className="inline" style={{ display: "block", marginTop: 8 }}>
              <span>任务文字（可选）</span>
              <textarea
                value={text}
                rows={4}
                placeholder="例如：周三前交实验报告，不少于 2000 字；第 5 章习题 3.1-3.5"
                onChange={(e) => setText(e.target.value)}
              />
            </label>

            <div className="row">
              <button
                type="button"
                className="primary"
                onClick={() => void extract()}
                disabled={busy}
              >
                {busy ? "识别中…" : "识别任务"}
              </button>
              {(text || images.length > 0) && (
                <button
                  type="button"
                  onClick={() => {
                    setText("");
                    setImages([]);
                    setDrafts([]);
                    setArtifactId(null);
                    setNotice(null);
                  }}
                >
                  清空
                </button>
              )}
            </div>
          </>
        )}
        {drafts.length > 0 && (
          <div style={{ marginTop: 12 }}>
            {entryMode === "extract" && <h3>待添加任务</h3>}
            {drafts.map((d, i) => (
              <div key={i} className="panel" style={{ margin: "8px 0" }}>
                <div className="formrow">
                  <label className="inline grow">
                    <span>任务名</span>
                    <input
                      value={d.title}
                      onChange={(e) => patchDraft(i, { title: e.target.value })}
                    />
                  </label>
                  <label className="inline">
                    <span>截止日期</span>
                    <input
                      type="date"
                      value={d.due}
                      onChange={(e) => patchDraft(i, { due: e.target.value })}
                    />
                  </label>
                  <label className="inline">
                    <span>预计耗时（分钟）</span>
                    <input
                      type="number"
                      min={5}
                      max={1440}
                      step={5}
                      value={d.est}
                      placeholder="如 60"
                      onChange={(e) => patchDraft(i, { est: e.target.value })}
                    />
                  </label>
                  <label className="inline">
                    <span>科目</span>
                    <select
                      value={d.course_code ?? ""}
                      onChange={(e) => patchDraft(i, { course_code: e.target.value || null })}
                    >
                      <option value="">未归类</option>
                      {courses.map((c) => (
                        <option key={c.code} value={c.code}>
                          {c.name}（{c.code}）
                        </option>
                      ))}
                    </select>
                  </label>
                  <label className="inline" title="排期时模型必须把这块放进你选的时段">
                    <span>期望完成时段</span>
                    <select
                      value={d.prefer}
                      onChange={(e) => patchDraft(i, { prefer: e.target.value })}
                    >
                      {PREFER_OPTIONS.map((o) => (
                        <option key={o.key} value={o.key}>
                          {o.label}
                        </option>
                      ))}
                    </select>
                  </label>
                  {d.prefer === "custom" && (
                    <label className="inline">
                      <span>自定义时段</span>
                      <span className="segin">
                        <input
                          type="time"
                          value={d.pStart}
                          onChange={(e) => patchDraft(i, { pStart: e.target.value })}
                        />
                        <span className="tilde">~</span>
                        <input
                          type="time"
                          value={d.pEnd}
                          onChange={(e) => patchDraft(i, { pEnd: e.target.value })}
                        />
                      </span>
                    </label>
                  )}
                </div>
                <label className="inline" style={{ display: "block" }}>
                  <span>具体要求</span>
                  <textarea
                    rows={2}
                    value={d.detail ?? ""}
                    onChange={(e) => patchDraft(i, { detail: e.target.value })}
                  />
                </label>
                <div className="row">
                  {!d.due && (
                    <span className="meta" style={{ color: "#b45309" }}>
                      请选择截止日期
                    </span>
                  )}
                  <button
                    type="button"
                    className="primary"
                    disabled={busy}
                    onClick={() => void saveDraft(i)}
                  >
                    添加任务
                  </button>
                  <button
                    type="button"
                    onClick={() => setDrafts((list) => list.filter((_, idx) => idx !== i))}
                  >
                    丢弃
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </dialog>
    </div>
  );
}
