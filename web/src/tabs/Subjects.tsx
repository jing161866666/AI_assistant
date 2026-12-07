import type { ReactNode } from "react";
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api.ts";
import HabitInputPanel from "../components/HabitInputPanel.tsx";
import type { SubjectSummary } from "../types.ts";

type Chapter = {
  chapter_no: number;
  chapter_title: string;
  library_title?: string;
  status: string;
};
type Modal = "add" | "settings" | "update" | "chapter" | null;
async function request<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  const res = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error ?? "操作失败");
  return data as T;
}
function Dialog({
  title,
  children,
  onClose,
  busy,
}: {
  title: string;
  children: ReactNode;
  onClose: () => void;
  busy: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    ref.current?.showModal();
  }, []);
  return (
    <dialog
      ref={ref}
      className="subject-dialog"
      aria-label={title}
      onCancel={(e) => {
        e.preventDefault();
        if (!busy) onClose();
      }}
    >
      <header>
        <h3>{title}</h3>
        <button type="button" aria-label="关闭" disabled={busy} onClick={onClose}>
          ×
        </button>
      </header>
      {children}
    </dialog>
  );
}
function Bar({ value, green = false }: { value: number | null; green?: boolean }) {
  return (
    <div
      className={`subject-bar${green ? " green" : ""}`}
      role="progressbar"
      aria-label={green ? "错题处理率" : "章节完成率"}
      aria-valuenow={value ?? undefined}
      aria-valuemin={0}
      aria-valuemax={100}
    >
      <span style={{ width: `${value ?? 0}%` }} />
    </div>
  );
}
const percent = (n: number, d: number) => (d > 0 ? Math.round((n / d) * 100) : null);
const rateLabel = (n: number | null) => (n == null ? "—" : `${n}%`);

export default function Subjects({
  subjects,
  onPickCourse,
  onChanged,
  onOpenMistakes,
}: {
  subjects: SubjectSummary[];
  onPickCourse: (code: string) => void;
  onChanged: () => void;
  onOpenMistakes: (code: string) => void;
}) {
  const [selected, setSelected] = useState<string | null>(null);
  const [chapters, setChapters] = useState<Record<string, Chapter[]>>({});
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [modal, setModal] = useState<Modal>(null);
  const [allChapters, setAllChapters] = useState(false);
  const [name, setName] = useState("");
  const [code, setCode] = useState("");
  const [chapterNo, setChapterNo] = useState(1);
  const [markEarlier, setMarkEarlier] = useState(true);
  const [chapterStatus, setChapterStatus] = useState("not_started");
  const [query, setQuery] = useState("");
  const subject = subjects.find((s) => s.code === selected);
  const refreshChapters = useCallback(async () => {
    return Object.fromEntries(
      await Promise.all(
        subjects.map(async (s) => {
          const r = await request<{ chapters: Chapter[] }>(
            `/api/progress/chapters?course=${encodeURIComponent(s.code)}`,
          );
          return [s.code, r.chapters] as const;
        }),
      ),
    );
  }, [subjects]);
  useEffect(() => {
    let active = true;
    setLoading(true);
    setErr("");
    void refreshChapters()
      .then((r) => {
        if (active) setChapters(r);
      })
      .catch((e) => {
        if (active) setErr((e as Error).message);
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [refreshChapters]);
  useEffect(() => {
    if (selected && !subjects.some((s) => s.code === selected)) setSelected(null);
  }, [subjects, selected]);
  const progress = (s: SubjectSummary) => {
    const rows = chapters[s.code] ?? [];
    const done = rows.filter((c) => c.status === "done").length;
    const current = rows.find((c) => c.status === "learning");
    const total = s.textbook_ready && s.chapters > 0 ? s.chapters : 0;
    return { done, current, total, rate: percent(done, total) };
  };
  const pick = (s: SubjectSummary) => {
    setSelected(s.code);
    onPickCourse(s.code);
    setAllChapters(false);
    setErr("");
  };
  const mutate = async (work: () => Promise<unknown>) => {
    setBusy(true);
    setErr("");
    try {
      await work();
      setChapters(await refreshChapters());
      onChanged();
      setModal(null);
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const rows = subject ? (chapters[subject.code] ?? []) : [];
  const p = subject ? progress(subject) : null;
  const known = subjects.filter((s) => s.textbook_ready && s.chapters > 0);
  const totalChapters = known.reduce((n, s) => n + s.chapters, 0);
  const doneChapters = known.reduce((n, s) => n + progress(s).done, 0);
  const errors = subjects.reduce((n, s) => n + s.mistakes.total, 0);
  const unresolved = subjects.reduce((n, s) => n + s.mistakes.unresolved, 0);
  const openSettings = () => {
    if (subject) {
      setName(subject.name);
      setModal("settings");
    }
  };
  const openUpdate = () => {
    setChapterNo(p?.current?.chapter_no ?? (rows.length ? rows[0].chapter_no : 1));
    setMarkEarlier(true);
    setModal("update");
  };
  const saveUpdate = () =>
    subject &&
    void mutate(async () => {
      if (!Number.isInteger(chapterNo) || chapterNo < 1 || chapterNo > 40)
        throw new Error("请选择 1–40 之间的章节");
      await request(markEarlier ? "/api/progress/advance" : "/api/progress", "POST", {
        course: subject.code,
        chapterNo,
        status: "learning",
      });
    });
  return (
    <div className="subjects-workspace">
      <header className="subjects-header">
        <h2>科目与进度</h2>
        <button
          type="button"
          className="primary"
          onClick={() => {
            setName("");
            setCode("");
            setErr("");
            setModal("add");
          }}
        >
          ＋ 添加科目
        </button>
      </header>
      <div className="subjects-layout">
        <aside className="subjects-nav" aria-label="科目导航">
          <button
            type="button"
            className={selected == null ? "selected" : ""}
            onClick={() => {
              setSelected(null);
              setErr("");
            }}
          >
            ▦ 总览
          </button>
          <p>我的科目</p>
          {subjects.map((s) => (
            <button
              type="button"
              key={s.code}
              className={selected === s.code ? "selected" : ""}
              onClick={() => pick(s)}
            >
              <strong>{s.name}</strong>
              <small>
                {loading
                  ? "加载中…"
                  : progress(s).current
                    ? `正在学第 ${progress(s).current!.chapter_no} 章`
                    : progress(s).done
                      ? `已完成 ${progress(s).done} 章`
                      : "尚未记录"}
              </small>
            </button>
          ))}
          {!subjects.length && <p>暂无科目</p>}
        </aside>
        <section className="subjects-content">
          {!modal && err && (
            <div className="alert errbox" role="alert">
              {err}
            </div>
          )}
          {subject && p ? (
            <>
              <div className="subject-heading">
                <h3>{subject.name}</h3>
                <button type="button" onClick={openSettings}>
                  更多 ···
                </button>
              </div>
              <div className="subject-current">
                <div>
                  <h4>
                    {p.current
                      ? `正在学第 ${p.current.chapter_no} 章`
                      : p.done
                        ? "暂无在学章节"
                        : "尚未记录进度"}
                  </h4>
                  {p.current && <p>{p.current.chapter_title}</p>}
                </div>
                <button
                  type="button"
                  className="primary"
                  disabled={loading || busy}
                  onClick={openUpdate}
                >
                  更新进度
                </button>
              </div>
              <div className="subject-metrics detail">
                <div>
                  <span>章节完成</span>
                  <div className="subject-metric-value">
                    <b>{loading ? "—" : rateLabel(p.rate)}</b>
                    <small>
                      {loading ? "加载中…" : `${p.done}${p.total ? ` / ${p.total}` : ""} 章已完成`}
                    </small>
                  </div>
                  <Bar value={loading ? null : p.rate} />
                </div>
                <div>
                  <span>错题处理率</span>
                  <div className="subject-metric-value">
                    <b>
                      {rateLabel(
                        percent(
                          subject.mistakes.total - subject.mistakes.unresolved,
                          subject.mistakes.total,
                        ),
                      )}
                    </b>
                    <small>
                      已掌握 {subject.mistakes.total - subject.mistakes.unresolved} /{" "}
                      {subject.mistakes.total} 题
                    </small>
                  </div>
                  <Bar
                    green
                    value={percent(
                      subject.mistakes.total - subject.mistakes.unresolved,
                      subject.mistakes.total,
                    )}
                  />
                  <div className="subject-mistake-link">
                    <span>未掌握 {subject.mistakes.unresolved} 题</span>
                    <button type="button" onClick={() => onOpenMistakes(subject.code)}>
                      查看错题 →
                    </button>
                  </div>
                </div>
              </div>
              <div className="subject-chapter-heading">
                <h4>章节</h4>
              </div>
              {loading ? (
                <p className="subject-empty">加载中…</p>
              ) : rows.length ? (
                <div className="subject-chapters">
                  {(allChapters ? rows : rows.slice(0, 7)).map((c) => (
                    <button
                      type="button"
                      key={c.chapter_no}
                      className={`subject-chapter ${c.status}`}
                      onClick={() => {
                        setChapterNo(c.chapter_no);
                        setName(c.chapter_title);
                        setChapterStatus(c.status);
                        setModal("chapter");
                      }}
                    >
                      <span className="chapter-circle">{c.status === "done" ? "✓" : ""}</span>
                      <span className="chapter-number">第 {c.chapter_no} 章</span>
                      <strong>{c.chapter_title}</strong>
                      <small>
                        {c.status === "done"
                          ? "已完成"
                          : c.status === "learning"
                            ? "在学"
                            : "未开始"}
                      </small>
                    </button>
                  ))}
                  {rows.length > 7 && (
                    <button
                      className="subject-expand"
                      type="button"
                      onClick={() => setAllChapters((v) => !v)}
                    >
                      {allChapters ? "收起" : `展开其余 ${rows.length - 7} 章 ⌄`}
                    </button>
                  )}
                </div>
              ) : (
                <div className="subject-empty">
                  <p>尚未添加章节目录</p>
                  <button type="button" onClick={openUpdate}>
                    填写当前学习章节
                  </button>
                </div>
              )}
              {!loading && !p.total && rows.length > 0 && (
                <p className="subject-footnote">尚未导入教材目录，暂不计算完成比例。</p>
              )}
            </>
          ) : (
            <>
              <div className="subject-heading">
                <h3>学习总览</h3>
              </div>
              <div className="subject-metrics overview">
                <div>
                  <span>章节完成率</span>
                  <div className="subject-metric-value">
                    <b>{loading ? "—" : rateLabel(percent(doneChapters, totalChapters))}</b>
                    <small>
                      {doneChapters} / {totalChapters} 章
                    </small>
                  </div>
                </div>
                <div>
                  <span>错题处理率</span>
                  <div className="subject-metric-value">
                    <b>{rateLabel(percent(errors - unresolved, errors))}</b>
                    <small>
                      {errors - unresolved} / {errors} 题
                    </small>
                  </div>
                </div>
                <div>
                  <span>未掌握错题</span>
                  <div className="subject-metric-value">
                    <b>{unresolved}</b>
                    <small>共 {errors} 道错题</small>
                  </div>
                </div>
              </div>
              <div className="subject-table-heading">
                <h4>科目进度</h4>
                <input
                  aria-label="筛选科目"
                  placeholder="筛选科目"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
              </div>
              <div className="subject-table-scroll">
                <table className="subject-table">
                  <thead>
                    <tr>
                      <th>科目</th>
                      <th>当前学习</th>
                      <th>章节完成</th>
                      <th>错题处理</th>
                      <th>未掌握</th>
                      <th>习惯</th>
                    </tr>
                  </thead>
                  <tbody>
                    {subjects
                      .filter(
                        (s) =>
                          s.name.includes(query) ||
                          s.code.toLowerCase().includes(query.toLowerCase()),
                      )
                      .map((s) => {
                        const sp = progress(s);
                        const mr = percent(
                          s.mistakes.total - s.mistakes.unresolved,
                          s.mistakes.total,
                        );
                        return (
                          <tr key={s.code}>
                            <td>
                              <button type="button" onClick={() => pick(s)}>
                                {s.name}
                              </button>
                            </td>
                            <td>
                              {loading ? "—" : sp.current ? `第 ${sp.current.chapter_no} 章` : "—"}
                            </td>
                            <td>
                              <span>
                                {loading ? "—" : `${sp.done}${sp.total ? ` / ${sp.total}` : ""} 章`}
                              </span>
                              <Bar value={loading ? null : sp.rate} />
                            </td>
                            <td>
                              <span>{rateLabel(mr)}</span>
                              <Bar value={mr} green />
                            </td>
                            <td>
                              <span className={s.mistakes.unresolved ? "subject-unresolved" : ""}>
                                {s.mistakes.unresolved}
                              </span>
                            </td>
                            <td>{s.habits} 条</td>
                          </tr>
                        );
                      })}
                  </tbody>
                </table>
              </div>
              {!subjects.length && <p className="subject-empty">添加科目，开始记录学习进度。</p>}
              <p className="subject-footnote">
                章节完成率仅统计有教材目录的科目；错题处理率按已掌握错题计算。
              </p>
            </>
          )}
        </section>
        {subject && (
          <HabitInputPanel
            subjects={subjects.map((s) => ({ code: s.code, name: s.name }))}
            onChanged={onChanged}
            fixedScope={subject.code}
            hideInvestment
            hideResources
            title={`${subject.name} 的学习习惯`}
          />
        )}
      </div>
      {modal && (
        <Dialog
          title={
            modal === "add"
              ? "添加科目"
              : modal === "settings"
                ? "科目设置"
                : modal === "chapter"
                  ? `第 ${chapterNo} 章`
                  : "更新进度"
          }
          busy={busy}
          onClose={() => setModal(null)}
        >
          {err && (
            <div className="alert errbox" role="alert">
              {err}
            </div>
          )}
          {modal === "add" && (
            <form
              onSubmit={(e) => {
                e.preventDefault();
                void mutate(() => api.addSubject({ code: code.trim(), name: name.trim() }));
              }}
            >
              <label>
                科目名称
                <input
                  required
                  maxLength={60}
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                />
              </label>
              <label>
                科目代码
                <input
                  required
                  maxLength={16}
                  placeholder="如 PY、MATH"
                  value={code}
                  onChange={(e) => setCode(e.target.value.toUpperCase())}
                />
              </label>
              <footer>
                <button type="button" disabled={busy} onClick={() => setModal(null)}>
                  取消
                </button>
                <button type="submit" className="primary" disabled={busy}>
                  添加科目
                </button>
              </footer>
            </form>
          )}
          {modal === "update" && (
            <form
              onSubmit={(e) => {
                e.preventDefault();
                saveUpdate();
              }}
            >
              <label htmlFor="subject-chapter-input">
                正在学习
                {subject?.textbook_ready && rows.length ? (
                  <select
                    id="subject-chapter-input"
                    value={chapterNo}
                    onChange={(e) => setChapterNo(Number(e.target.value))}
                  >
                    {rows.map((c) => (
                      <option value={c.chapter_no} key={c.chapter_no}>
                        第 {c.chapter_no} 章　{c.chapter_title}
                      </option>
                    ))}
                  </select>
                ) : (
                  <input
                    id="subject-chapter-input"
                    aria-label="正在学习章节"
                    type="number"
                    required
                    min={1}
                    max={40}
                    value={chapterNo}
                    onChange={(e) => setChapterNo(Number(e.target.value))}
                  />
                )}
              </label>
              <label className="subject-check">
                <input
                  type="checkbox"
                  checked={markEarlier}
                  onChange={(e) => setMarkEarlier(e.target.checked)}
                />
                将之前章节标为已完成
              </label>
              <footer>
                <button type="button" disabled={busy} onClick={() => setModal(null)}>
                  取消
                </button>
                <button type="submit" className="primary" disabled={busy}>
                  {busy ? "保存中…" : "保存进度"}
                </button>
              </footer>
            </form>
          )}
          {modal === "chapter" && subject && (
            <form
              onSubmit={(e) => {
                e.preventDefault();
                void mutate(async () => {
                  await request(`/api/progress/chapters/${chapterNo}`, "PUT", {
                    course: subject.code,
                    title: name,
                  });
                  await request("/api/progress", "POST", {
                    course: subject.code,
                    chapterNo,
                    status: chapterStatus,
                  });
                });
              }}
            >
              <label>
                章节名称
                <input
                  required
                  maxLength={60}
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                />
              </label>
              <label>
                学习状态
                <select value={chapterStatus} onChange={(e) => setChapterStatus(e.target.value)}>
                  <option value="not_started">未开始</option>
                  <option value="learning">在学</option>
                  <option value="done">已完成</option>
                </select>
              </label>
              <footer>
                <button type="button" disabled={busy} onClick={() => setModal(null)}>
                  取消
                </button>
                <button type="submit" className="primary" disabled={busy}>
                  保存
                </button>
              </footer>
            </form>
          )}
          {modal === "settings" && subject && (
            <>
              <label>
                科目名称
                <input value={name} maxLength={60} onChange={(e) => setName(e.target.value)} />
              </label>
              <div className="subject-library">
                <span>教材目录</span>
                <span>
                  {subject.textbook_ready ? `已导入，共 ${subject.chapters} 章` : "尚未导入教材"}
                </span>
              </div>
              <div className="subject-settings-actions">
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => {
                    if (window.confirm("重置本科目的全部学习进度？"))
                      void mutate(() =>
                        request(
                          `/api/progress?course=${encodeURIComponent(subject.code)}`,
                          "DELETE",
                        ),
                      );
                  }}
                >
                  重置进度
                </button>
                <button
                  type="button"
                  disabled={busy}
                  onClick={() => {
                    if (window.confirm(`停用「${subject.name}」？已有记录会保留。`))
                      void mutate(() => api.archiveSubject(subject.code));
                  }}
                >
                  停用科目
                </button>
              </div>
              <footer>
                <button type="button" disabled={busy} onClick={() => setModal(null)}>
                  取消
                </button>
                <button
                  type="button"
                  className="primary"
                  disabled={busy || !name.trim()}
                  onClick={() =>
                    void mutate(async () => {
                      await api.updateSubject(subject.code, { name: name.trim() });
                    })
                  }
                >
                  保存
                </button>
              </footer>
            </>
          )}
        </Dialog>
      )}
    </div>
  );
}
