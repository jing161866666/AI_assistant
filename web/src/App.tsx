import { useCallback, useEffect, useState } from "react";
import { api } from "./api.ts";
import { useJobs } from "./jobs.tsx";
import Ask from "./tabs/Ask.tsx";
import Habits from "./tabs/Habits.tsx";
import Mistakes from "./tabs/Mistakes.tsx";
import Review from "./tabs/Review.tsx";
import Schedule from "./tabs/Schedule.tsx";
import Setup from "./tabs/Setup.tsx";
import Subjects from "./tabs/Subjects.tsx";
import TodoTab from "./tabs/Todo.tsx";
import type { CourseInfo, SubjectSummary, WeekResponse } from "./types.ts";

type Tab = "schedule" | "todo" | "ask" | "review" | "mistakes" | "subjects" | "habits";

const TABS: Array<{ key: Tab; label: string; icon: string }> = [
  {
    key: "schedule",
    label: "日程表",
    icon: "M7 3v3M17 3v3M4.5 8.5h15M5.5 5h13A2 2 0 0 1 20.5 7v12a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2Z",
  },
  {
    key: "todo",
    label: "任务清单",
    icon: "M4.5 6.5A1.5 1.5 0 0 1 6 5h12a1.5 1.5 0 0 1 1.5 1.5v11A1.5 1.5 0 0 1 18 19H6a1.5 1.5 0 0 1-1.5-1.5v-11ZM8 12.2l2.3 2.3 4.9-5",
  },
  {
    key: "ask",
    label: "教材问答",
    icon: "M6 4h11a2 2 0 0 1 2 2v13a1 1 0 0 1-1 1H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2ZM8 8.5h7M8 12.5h7",
  },
  {
    key: "review",
    label: "答案批改",
    icon: "M4 20h3.7L19 8.7a2 2 0 0 0-2.8-2.8L5 17.2V20ZM14.7 7.3l2 2",
  },
  {
    key: "mistakes",
    label: "错题本",
    icon: "M7 3h11a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM8 3v18M11 8h6M11 12h6M11 16h4M3 7h3M3 12h3M3 17h3",
  },
  {
    key: "subjects",
    label: "科目与进度",
    icon: "M12 3 3 7.5 12 12l9-4.5L12 3ZM3 12.6l9 4.5 9-4.5M3 17l9 4.5 9-4.5",
  },
  {
    key: "habits",
    label: "我的习惯",
    icon: "M12 20.5s-7-4.3-7-9.2A4.3 4.3 0 0 1 12 8a4.3 4.3 0 0 1 7 3.3c0 4.9-7 9.2-7 9.2Z",
  },
];

/** 用户选过的科目记在本地，下次打开还是它 */
const COURSE_KEY = "ai-study.course";
const SETUP_SKIPPED_KEY = "ai-study.setup-skipped";

export default function App() {
  const [tab, setTab] = useState<Tab>("schedule");
  const [data, setData] = useState<WeekResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [mkVersion, setMkVersion] = useState(0);
  /** 当前科目：后端不再有隐式默认，选不到科目就不能用错题/解题/进度 */
  const [courses, setCourses] = useState<CourseInfo[]>([]);
  const [subjects, setSubjects] = useState<SubjectSummary[]>([]);
  const [course, setCourse] = useState<string>("");
  /** 首次设置：没有课程日程时自动弹出课表导入 */
  const [setupNeeded, setSetupNeeded] = useState(false);
  const [showSetup, setShowSetup] = useState(false);
  const [setupSkipped, setSetupSkipped] = useState(() => {
    try {
      return sessionStorage.getItem(SETUP_SKIPPED_KEY) === "1";
    } catch {
      return false;
    }
  });

  const { jobs, running } = useJobs();
  const busyTabs = new Set(jobs.filter((j) => j.status === "running").map((j) => j.id));

  /** 不传 week 时由服务端按系统时间定位当前周 */
  const load = useCallback(async (week?: number) => {
    setLoading(true);
    setError(null);
    try {
      setData(await api.week(week));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setLoading(false);
    }
  }, []);

  /**
   * 科目清单（注册表 + 每科概况）。
   * 加科目/停用科目后要重新拉一次，否则科目选择器还是旧的。
   */
  const loadCourses = useCallback(async () => {
    try {
      const r = await api.courses();
      /**
       * 兼容旧后端：静态前端是从磁盘现读的，但后端进程可能是改代码之前启动的。
       * 旧版 /api/courses 没有 subjects 字段，直接 set 会让整页白屏——
       * 这里降级成空数组，并明确告诉用户"重启后端"，而不是给一串 undefined。
       */
      const list = Array.isArray(r.courses) ? r.courses : [];
      const subs = Array.isArray(r.subjects) ? r.subjects : [];
      setCourses(list);
      setSubjects(subs);
      if (!Array.isArray(r.subjects)) {
        setError("后端进程还是旧版本（缺少科目接口）：请重启后端，否则科目/进度总览不可用");
        return;
      }
      const saved = localStorage.getItem(COURSE_KEY) ?? "";
      /**
       * 进度与错题本展示全部启用科目：
       * AI 开关只控制模型辅助，不限制本地进度与错题查看。
       */
      const pool = list.filter((c) => c.active);
      const pick =
        pool.find((c) => c.code === saved && c.textbookReady)?.code ??
        pool.find((c) => c.code === r.defaultCourse && c.textbookReady)?.code ??
        pool.find((c) => c.textbookReady)?.code ??
        pool[0]?.code ??
        "";
      setCourse(pick);
      if (!pick) {
        setError(list.length === 0 ? "还没有科目" : "还没有可用科目");
      }
    } catch (e) {
      setError((e as Error).message);
    }
  }, []);

  useEffect(() => {
    void load();
    void loadCourses();
    void api
      .setupStatus()
      .then((s) => setSetupNeeded(s.needsSetup))
      .catch(() => void 0);
  }, [load, loadCourses]);

  const pickCourse = (code: string): void => {
    setCourse(code);
    localStorage.setItem(COURSE_KEY, code);
  };

  /** 进度/错题本的可选科目：全部启用的课程 */
  const aiCourses = courses.filter((c) => c.active);

  return (
    <div className="app">
      <aside className="side">
        <div className="brand" title="AI 学习伙伴">
          <span className="logo" aria-hidden="true">
            <svg
              viewBox="0 0 24 24"
              aria-hidden="true"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.7"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              <path d="M12 5.5C9 3.8 5.5 4 3 5v14c3-1 6-1 9 .5 3-1.5 6-1.5 9-.5V5c-2.5-1-6-1.2-9 .5ZM12 5.5v14M6 8h3M15 8h3" />
            </svg>
          </span>
          <div>
            <h1>AI 学习伙伴</h1>
            <p className="sub">
              {data
                ? `${data.term.name} 第 ${data.context.currentWeek > 0 ? data.context.currentWeek : "—"} 周，今天 ${data.today}`
                : "加载中…"}
            </p>
          </div>
        </div>

        <nav className="tabs" aria-label="主要功能">
          {TABS.map((t) => (
            <button
              type="button"
              key={t.key}
              className={tab === t.key ? "on" : ""}
              aria-label={t.label}
              aria-current={tab === t.key ? "page" : undefined}
              onClick={() => setTab(t.key)}
            >
              <svg viewBox="0 0 24 24" aria-hidden="true">
                <path d={t.icon} />
              </svg>
              <span className="nav-tooltip" aria-hidden="true">
                {t.label}
              </span>
              {busyTabs.has(t.key) && <span className="dot" title="后台还在跑，结果会保留" />}
            </button>
          ))}
          {/* 日程/问教材/改错由模型在勾选科目里判；错题本显式选择归档科目 */}
        </nav>
      </aside>

      <main className="main">
        {aiCourses.length > 0 && tab === "mistakes" && (
          <label className="side-course">
            <span>错题本科目</span>
            <select value={course} onChange={(e) => pickCourse(e.target.value)}>
              {aiCourses.map((c) => (
                <option key={c.code} value={c.code}>
                  {c.name}（{c.code}）
                </option>
              ))}
            </select>
          </label>
        )}

        {running > 0 && (
          <div className="jobbar">
            <span className="spin">⟳</span>
            {jobs
              .filter((j) => j.status === "running")
              .map((j) => j.label)
              .join("、")}
            进行中 —— 可以切到别的页面继续看别的，回来结果还在
          </div>
        )}

        {error && (
          <div className="alert errbox">
            接口出错：{error}
            <br />
            确认后端已启动（npm run dev），地址 http://127.0.0.1:8787
          </div>
        )}

        {tab === "schedule" &&
          (data ? (
            <Schedule
              data={data}
              loading={loading}
              onWeek={(w) => void load(w)}
              onRefresh={() => void load()}
            />
          ) : (
            <div className="center">加载中…</div>
          ))}

        {tab === "todo" && <TodoTab />}

        {tab === "ask" && (
          // 不传 course：后端先按勾选科目分流，判不出就只作答（不引教材）
          <Ask course="" onPickCourse={pickCourse} />
        )}
        {tab === "review" && <Review course="" onSaved={() => setMkVersion((v) => v + 1)} />}
        {tab === "mistakes" &&
          (course ? (
            <Mistakes key={`${mkVersion}-${course}`} course={course} />
          ) : (
            <div className="center">先在「科目与进度」页添加科目</div>
          ))}
        {tab === "subjects" && (
          <Subjects
            subjects={subjects}
            onPickCourse={pickCourse}
            onChanged={() => void loadCourses()}
            onOpenMistakes={(code) => {
              pickCourse(code);
              setTab("mistakes");
            }}
          />
        )}
        {tab === "habits" && <Habits subjects={subjects} onChanged={() => void loadCourses()} />}
      </main>

      {((setupNeeded && !setupSkipped) || showSetup) && (
        <Setup
          onClose={() => {
            setSetupSkipped(true);
            setShowSetup(false);
            try {
              sessionStorage.setItem(SETUP_SKIPPED_KEY, "1");
            } catch {
              // Storage may be unavailable; closing still works for this page.
            }
          }}
          onDone={() => {
            setSetupNeeded(false);
            setShowSetup(false);
            void loadCourses();
            void load();
          }}
        />
      )}
    </div>
  );
}
