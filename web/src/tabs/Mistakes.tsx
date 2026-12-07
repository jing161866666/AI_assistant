import { useCallback, useEffect, useState } from "react";
import { api } from "../api.ts";
import MathText from "../components/MathText.tsx";
import { fileToDataUrl } from "../img.ts";
import type { Mistake, MistakeStats } from "../types.ts";
import { ERROR_LABEL } from "../types.ts";

/** 按所选科目展示错题，以掌握状态筛选。 */
export default function Mistakes({ course }: { course?: string }) {
  const [list, setList] = useState<Mistake[]>([]);
  const [stats, setStats] = useState<MistakeStats | null>(null);
  const [filter, setFilter] = useState<"all" | "unresolved" | "resolved">("all");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [open, setOpen] = useState<number | null>(null);
  /** 正在补传截图的错题 id（只影响那一张卡片） */
  const [upId, setUpId] = useState<number | null>(null);

  const load = useCallback(async () => {
    setBusy(true);
    setErr(null);
    try {
      if (!course) {
        setList([]);
        setStats(null);
        return;
      }
      const r = await api.mistakes(course);
      setList(r.mistakes);
      setStats(r.stats);
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  }, [course]);

  useEffect(() => {
    void load();
  }, [load]);

  const retry = async (id: number, correct: boolean): Promise<void> => {
    try {
      await api.attempt(id, correct);
      await load();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  const remove = async (id: number): Promise<void> => {
    try {
      await api.deleteMistake(id);
      await load();
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  const shown = list.filter(
    (m) => filter === "all" || (filter === "resolved" ? m.resolved === 1 : m.resolved === 0),
  );

  /** 补传截图：旧错题保存时没存原图，用户手里还有图就能补回来 */
  const attach = async (id: number, file: File): Promise<void> => {
    setUpId(id);
    setErr(null);
    try {
      const dataUrl = await fileToDataUrl(file);
      await api.attachMistakeImage(id, dataUrl);
      await load();
    } catch (e) {
      setErr(`补传截图失败：${(e as Error).message}`);
    } finally {
      setUpId(null);
    }
  };

  const card = (m: Mistake) => {
    const kps = safeJson(m.kp_codes);
    const expanded = open === m.id;
    /** 题干：旧截图题只有转录文字，标题是占位的「图片题」，这时用 raw_text 展示 */
    const raw = m.raw_text?.trim() ?? "";
    const stem = raw || m.title?.trim() || "暂无题干，请补传题目截图";
    return (
      <article className={`mk${m.resolved ? " done" : ""}`} key={m.id}>
        <header>
          <span className={`tag ${m.resolved === 1 ? "ok" : "pending"}`}>
            {m.resolved === 1 ? "已掌握" : "未掌握"}
          </span>
          <span className="mkdate">{m.saved_at.slice(0, 16)}</span>
          <button type="button" className="link" onClick={() => setOpen(expanded ? null : m.id)}>
            {expanded ? "收起答案" : "查看答案"}
          </button>
        </header>
        {m.artifact_id ? (
          // 用户给的是截图：优先显示原图，标题退为说明文字。
          // 转录文字只用来校对/检索，不替代用户自己的图。
          <a
            className="mkimgwrap"
            href={`/api/mistakes/${m.id}/image`}
            target="_blank"
            rel="noreferrer"
            title="点开看原图"
          >
            <img
              className="mkimg"
              src={`/api/mistakes/${m.id}/image`}
              alt="题目截图"
              loading="lazy"
            />
          </a>
        ) : null}
        {!m.artifact_id && (
          <div className="mk-question">
            <MathText text={stem} />
          </div>
        )}
        {!m.artifact_id && (m.source === "photo" || m.title === "图片题") && (
          <p className="mknoimg">
            这张错题是旧版本保存的，没有存原图；可以在下面「补传截图」补回来。
          </p>
        )}
        {(m.error_detail || m.error_type) && (
          <div className="mkcause">
            <span>错因</span>
            {m.error_type && (
              <span className="mk-error-type">{ERROR_LABEL[m.error_type] ?? m.error_type}</span>
            )}
            {m.error_detail && <p>{m.error_detail}</p>}
          </div>
        )}

        {expanded && (
          <div className="mkbody">
            {m.my_answer && (
              <>
                <h4>我的答案</h4>
                <MathText text={m.my_answer} />
              </>
            )}
            {m.correct_answer && (
              <>
                <h4>正确解法</h4>
                <MathText text={m.correct_answer} />
              </>
            )}
            {kps.length > 0 && (
              <div className="chips">
                {kps.map((k) => (
                  <span className="chip static" key={k}>
                    {k}
                  </span>
                ))}
              </div>
            )}
          </div>
        )}

        <footer>
          <span className="meta">
            重做 {m.attempts} 次
            {m.last_attempt_at ? ` · 最近 ${m.last_attempt_at.slice(0, 16)}` : ""}
          </span>
          <span className="acts">
            <label className="link mkupload" title="把截图挂到这条错题上（之后优先显示原图）">
              {upId === m.id ? "上传中…" : m.artifact_id ? "换图" : "补传截图"}
              <input
                type="file"
                accept="image/*"
                hidden
                disabled={upId === m.id}
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  e.target.value = "";
                  if (f) void attach(m.id, f);
                }}
              />
            </label>
            <button type="button" onClick={() => void retry(m.id, true)}>
              重做对了
            </button>
            <button type="button" onClick={() => void retry(m.id, false)}>
              还是错
            </button>
            <button type="button" className="danger" onClick={() => void remove(m.id)}>
              删除
            </button>
          </span>
        </footer>
      </article>
    );
  };

  return (
    <div className="page">
      <section className="panel">
        <div className="row between">
          <h2>错题本</h2>
          <button type="button" onClick={() => void load()} disabled={busy}>
            {busy ? "刷新中…" : "刷新"}
          </button>
        </div>
        <fieldset className="mistake-status-tabs" aria-label="按掌握状态筛选">
          {(
            [
              ["all", "全部", stats?.total ?? 0],
              ["unresolved", "未掌握", stats?.unresolved ?? 0],
              ["resolved", "已掌握", (stats?.total ?? 0) - (stats?.unresolved ?? 0)],
            ] as const
          ).map(([value, label, count]) => (
            <button
              type="button"
              key={value}
              aria-pressed={filter === value}
              onClick={() => setFilter(value)}
            >
              <span>{label}</span>
              <b>{count}</b>
            </button>
          ))}
        </fieldset>

        {err && <div className="alert errbox">{err}</div>}

        {!busy && !err && shown.length === 0 && (
          <p className="hint">
            {!course
              ? "请先选择科目"
              : list.length === 0
                ? "本科目暂无错题"
                : filter === "resolved"
                  ? "暂无已掌握的错题"
                  : "暂无未掌握的错题"}
          </p>
        )}
        <div className="mistakes" aria-busy={busy}>
          {shown.map(card)}
        </div>
      </section>
    </div>
  );
}

function safeJson(s: string | null): string[] {
  if (!s) return [];
  try {
    const v = JSON.parse(s) as unknown;
    return Array.isArray(v) ? v.map(String) : [];
  } catch {
    return [];
  }
}
