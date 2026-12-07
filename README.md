# AI 学习伙伴

接入大语言模型的本地学习助手：以**本地数据库作为延长上下文**，沉淀学习习惯、教材进度、日程与目标，(期望完成)向上汇聚为面向教师的教学改进反馈。

---

## 一、环境要求

| 组件 | 版本 | 说明 |
|---|---|---|
| Node.js | ≥ 22.5（已在 24.11.1 验证） | 唯一运行时 |
| SQLite | 内置（已验证 3.50.4） | `node:sqlite`，**无需安装** |
| 包管理器 | npm（已验证 11.6.2） | 暂用 npm |

## 二、快速开始

```
cd D:\AI学习伙伴

# 1. 下载
git clone https://github.com/jing161866666/AI_assistant.git
cd AI_assistant

# 2. 安装依赖
npm install
cd python
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[web]"
cd ..

# 3. 配置key
Copy-Item .env.example .env
notepad .env

# 4. 初始化数据库
npm run init-db          # 建表
npm run import:calendar  # 2026-2027 校历 + 节次
npm run import:timetable # 内置课表（空库安全）

# 5. 构建前端
npm run init-db          # 建表
npm run import:calendar  # 2026-2027 校历 + 节次
npm run import:timetable # 内置课表（空库安全）

# 6. 启动
# 必须在仓库根执行，否则 data 路径会落到 python/ 下面
$env:PYTHONPATH = "$PWD\python"
python -m study_core.cli init
python -m study_core.cli serve --port 8788

```

### 配置模型 Key

```powershell
Copy-Item .env.example .env
```

然后编辑 `.env`，**需填写第 5 行的 `LLM_API_KEY`**。



### 模型名实测

不同账号的模型池差异很大。当前分工如下（详见 **[模型应用.md](模型应用.md)**）：

| 角色 | 任务 | 模型 | 供应商 |
|---|---|---|---|
| reason | 解题| `deepseek-reasoner` | DeepSeek |
| fast | 「快答」 | `deepseek-chat` | DeepSeek |
| extract | 排日程、习惯抽取| `deepseek-chat` | DeepSeek |
| vision | 看图 / 转录 | `qwen3-vl-plus` | qwen（百炼） |
| embed | 向量化 | `qwen3.7-text-embedding`（dim=1024） | qwen（百炼） |

```powershell
npm run probe        # 拉 /v1/models 并逐个实测，输出可用模型
npm run test-llm     # 用真实代码路径验证五个角色
npm run bench:grade  # 判对错专项：错答案必须判错，否则禁止换模型
```


## 三、数据分层

```
data/learner.db         学生本地记忆库（私密，18 张表）
data/textbook/*.db      教材库（只读，按课程预构建）
data/uploads/           用户原始文件
data/exports/           导出的教师反馈报告
```
## 四、python大作业
1.主要功能已移植成python\
2.目前ts/python版都通过测试，共用同一data/learner.db\
3.
