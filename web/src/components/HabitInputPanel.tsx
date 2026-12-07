import { useCallback, useEffect, useState } from "react";
import { api } from "../api.ts";
import type { CourseResource, InvestmentSubject, ManualHabit, StudyWindow } from "../types.ts";

function downloadJson(filename: string, data: unknown): void {
  const blob = new Blob([JSON.stringify(data, null, 2)], {
    type: "application/json;charset=utf-8",
  });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

/**
 * 「我的学习习惯」—— 用户自己填，不靠模型猜。
 *
 * 三种东西，对应需求里的三类输入：
 *   1. 偏好时段（study_window）：8:00-9:00 写代码 → 排期优先放这个时间
 *   2. 学习方式/投入占比（learn_method / investment）：哪门课要多投入、怎么学
 *   3. 在用的网课/教辅（resource）：本地有就直接用，没有就标"缺"，走上传
 *
 * 作用域：可选个人共用或指定科目；已有习惯不重复展示，只能从面板末尾下载。
 */

const DIM_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "study_window", label: "偏好时段" },
  { value: "learn_method", label: "学习方式" },
  { value: "investment", label: "课下投入占比" },
  { value: "attention", label: "单次专注时长" },
  { value: "planning", label: "计划习惯" },
];

const KIND_OPTIONS = [
  { value: "netcourse", label: "网课" },
  { value: "guidebook", label: "教辅书" },
  { value: "textbook", label: "教材" },
  { value: "other", label: "其它" },
];

export default function HabitInputPanel({
  subjects,
  onChanged,
  fixedScope,
  hideInvestment,
  hideResources,
  title,
}: {
  /** 可选科目清单（来自科目注册表），只用来给习惯/资源选作用域 */
  subjects: Array<{ code: string; name: string }>;
  onChanged: () => void;
  /** 固定作用域：科目页传该科代码，「我的习惯」传空串；固定后隐藏作用域选择器 */
  fixedScope?: string;
  /** 科目页隐藏各科投入占比，避免与「我的习惯」重复 */
  hideInvestment?: boolean;
  /** 科目页隐藏「在用的网课 / 教辅」 */
  hideResources?: boolean;
  /** 面板标题 */
  title?: string;
}) {
  const [habits, setHabits] = useState<ManualHabit[]>([]);
  const [windows, setWindows] = useState<StudyWindow[]>([]);
  const [resources, setResources] = useState<CourseResource[]>([]);
  const [err, setErr] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);

  /**
   * 作用域：'' = 个人共用（所有科目通用）。
   * 这是本面板自己的选择，跟「我的进度」页当前在看哪科无关——
   * 否则在进度页切个科目，习惯就被悄悄绑到那一科上了。
   */
  const [scope, setScope] = useState(fixedScope ?? "");

  const [dim, setDim] = useState("study_window");
  const [key, setKey] = useState("");
  const [value, setValue] = useState("");

  const [rKind, setRKind] = useState("netcourse");
  const [rTitle, setRTitle] = useState("");
  const [rUrl, setRUrl] = useState("");
  const [rStatus, setRStatus] = useState("available");

  /** 投入占比：每门课一个 0-100 的数（0 = 水课，排期不给它分时间） */
  const [invest, setInvest] = useState<InvestmentSubject[]>([]);

  const load = useCallback(async (): Promise<void> => {
    try {
      const [h, w, r, inv] = await Promise.all([
        api.manualHabits(scope || undefined),
        api.studyWindows(scope || undefined),
        api.resources(scope || undefined),
        api.investments(),
      ]);
      setHabits(h.habits);
      setWindows(w.windows);
      setResources(r.resources);
      setInvest(inv.subjects);
    } catch (e) {
      setErr((e as Error).message);
    }
  }, [scope]);

  useEffect(() => {
    if (fixedScope !== undefined) setScope(fixedScope);
  }, [fixedScope]);

  useEffect(() => {
    void load();
  }, [load]);

  const setWeight = async (code: string, percent: number): Promise<void> => {
    setErr(null);
    setMsg(null);
    try {
      const r = await api.setInvestment(code, percent);
      setMsg(r.message);
      setInvest((prev) =>
        prev.map((s) =>
          s.code.toUpperCase() === code.toUpperCase() ? { ...s, weight: r.weight } : s,
        ),
      );
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  const addHabit = async (): Promise<void> => {
    setErr(null);
    setMsg(null);
    try {
      const r = await api.saveManualHabit({
        dimension: dim,
        key,
        value,
        course: scope || undefined,
      });
      setMsg(`${r.message}（作用域：${r.scope}）`);
      setKey("");
      setValue("");
      await load();
      onChanged();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  const addResource = async (): Promise<void> => {
    setErr(null);
    setMsg(null);
    try {
      const r = await api.saveResource({
        course: scope || undefined,
        kind: rKind,
        title: rTitle,
        url: rUrl || undefined,
        local_status: rStatus,
      });
      setMsg(r.message);
      setRTitle("");
      setRUrl("");
      await load();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  return (
    <section className="panel">
      <div className="row between">
        <h2>{title ?? "我的学习习惯（自己填）"}</h2>
      </div>

      {fixedScope === undefined && (
        <div className="row">
          <label className="inline">
            <span>作用域</span>
            <select value={scope} onChange={(e) => setScope(e.target.value)}>
              <option value="">个人共用（所有科目）</option>
              {subjects.map((s) => (
                <option key={s.code} value={s.code}>
                  仅 {s.name}（{s.code}）
                </option>
              ))}
            </select>
          </label>
        </div>
      )}

      {err && <div className="alert errbox">{err}</div>}
      {msg && <div className="alert">{msg}</div>}

      <div className="row">
        <select value={dim} onChange={(e) => setDim(e.target.value)}>
          {DIM_OPTIONS.map((d) => (
            <option key={d.value} value={d.value}>
              {d.label}
            </option>
          ))}
        </select>
        <input
          value={key}
          onChange={(e) => setKey(e.target.value)}
          placeholder={dim === "study_window" ? "20:00-22:00" : "名称 / 键"}
        />
        <input
          value={value}
          onChange={(e) => setValue(e.target.value)}
          placeholder={dim === "study_window" ? "这段时间想做什么" : "具体偏好"}
        />
        <button
          type="button"
          className="primary"
          onClick={() => void addHabit()}
          disabled={!key || !value}
        >
          记下来
        </button>
      </div>

      {!hideInvestment && (
        <>
          <h3>各科投入占比</h3>
          {invest.length > 0 && (
            <div className="setuptable">
              <table>
                <thead>
                  <tr>
                    <th>科目</th>
                    <th>投入占比</th>
                  </tr>
                </thead>
                <tbody>
                  {invest.map((s) => {
                    const pct = s.weight == null ? "" : String(Math.round(s.weight * 100));
                    return (
                      <tr key={s.code}>
                        <td>{s.name}</td>
                        <td>
                          <input
                            type="number"
                            min={0}
                            max={100}
                            step={10}
                            value={pct}
                            placeholder="未设"
                            style={{ width: 80 }}
                            onChange={(e) => {
                              const v = e.target.value;
                              setInvest((prev) =>
                                prev.map((x) =>
                                  x.code === s.code
                                    ? { ...x, weight: v === "" ? null : Number(v) / 100 }
                                    : x,
                                ),
                              );
                            }}
                            onBlur={(e) => {
                              const v = Number(e.target.value);
                              if (Number.isFinite(v)) void setWeight(s.code, v);
                            }}
                          />
                          <span className="meta"> %</span>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}

      {!hideResources && (
        <>
          <h3>在用的网课 / 教辅</h3>
          <div className="row">
            <select value={rKind} onChange={(e) => setRKind(e.target.value)}>
              {KIND_OPTIONS.map((k) => (
                <option key={k.value} value={k.value}>
                  {k.label}
                </option>
              ))}
            </select>
            <input
              value={rTitle}
              onChange={(e) => setRTitle(e.target.value)}
              placeholder="名称，如 CS50 / 王道数据结构"
            />
            <input
              value={rUrl}
              onChange={(e) => setRUrl(e.target.value)}
              placeholder="链接（可留空）"
            />
            <select value={rStatus} onChange={(e) => setRStatus(e.target.value)}>
              <option value="available">已有</option>
              <option value="missing">缺，待上传</option>
              <option value="unknown">不确定</option>
            </select>
            <button type="button" onClick={() => void addResource()} disabled={!rTitle}>
              添加资源
            </button>
          </div>

          {resources.length > 0 && (
            <div className="setuptable">
              <table>
                <thead>
                  <tr>
                    <th>名称</th>
                    <th>类型</th>
                    <th>状态</th>
                    <th>链接</th>
                  </tr>
                </thead>
                <tbody>
                  {resources.map((r) => (
                    <tr key={r.id}>
                      <td>{r.title}</td>
                      <td>{KIND_OPTIONS.find((k) => k.value === r.kind)?.label ?? r.kind}</td>
                      <td>
                        {r.local_status === "uploaded"
                          ? "已上传"
                          : r.local_status === "missing"
                            ? "缺，待上传"
                            : r.local_status === "unknown"
                              ? "不确定"
                              : "已有"}
                      </td>
                      <td>
                        {r.url ? (
                          <a href={r.url} target="_blank" rel="noreferrer">
                            {r.url}
                          </a>
                        ) : (
                          "—"
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}

      <div className="row between" style={{ marginTop: 20 }}>
        <h3>已有学习习惯</h3>
        <button
          type="button"
          onClick={() =>
            downloadJson(`学习习惯-${scope || "全部科目"}.json`, {
              exported_at: new Date().toISOString(),
              scope: scope || null,
              habits: habits,
              study_windows: windows,
            })
          }
          disabled={habits.length === 0 && windows.length === 0}
          title="下载当前作用域下已有的自述习惯和偏好时段"
        >
          下载已有习惯
        </button>
      </div>
    </section>
  );
}
