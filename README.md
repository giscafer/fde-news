# FDE 日报（Agent 开发主题）

每天 8:30（GMT+8）自动抓取并生成「FDE 日报」，编译为**静态网页**发布到 **Surge**（`fde-news.surge.sh`）取得分享链接，再经 **钉钉机器人** 推送**单条**链接消息到你的群（不再多条刷屏）。另有 **FDE 周报**（上一 ISO 周，随后周一约 10:00 产出）与 **FDE 月报**（上一历月，每月 1 日约 10:30 产出），只发布到站点、**不推钉钉**。

## 覆盖方向

| 方向 | 关注内容 |
| --- | --- |
| AI Agent | 新框架 / 平台 / 能力发布 / 重要实践 |
| 大模型版本更新 | GPT / Claude / Gemini / Llama / Qwen / DeepSeek 等模型版本、发布、评测 |
| Palantir Ontology | Ontology SDK / AIP / 产品与案例更新 |
| Harness | CI/CD / 软件交付 / AI DevOps / 产品更新 |
| 热门开源项目 | 当日/近期热门仓库，重点 AI Agent / 大模型工具 / DevOps·CI-CD 相关 |
| 相关论文 | 近 7 天与主题相关的 arXiv / 顶会论文，优先 AI Agent / LLM 可靠性与推理 / Ontology / Agent 基础设施 |
| 工具与工程实践 | Cursor / Claude Code / MCP / Agent harness / eval / observability |
| 风险与安全 | Agent 安全、供应链、越权、数据泄露；无则注明今日无重大更新 |

每条资讯尽量标注：**影响面**（高/中/低）、**对 FDE/落地工程师的启示**（1 句）、可选 **可动手** 建议。要点速览含 **必读 Top3**、**可收藏工具/仓库**、**一句话趋势**。

## 目录结构

```
agent-morning-report/
├── README.md          # 本说明
├── template.md        # 早报模板
├── template-weekly.md # 周报模板
├── template-monthly.md# 月报模板
├── PROMPT.md          # 日报自动化 prompt（与定时任务保持一致）
├── PROMPT-weekly.md   # 周报执行 prompt（不推钉钉）
├── PROMPT-monthly.md  # 月报执行 prompt（不推钉钉）
├── build_site.py      # Markdown → 静态网页站点 public/（含日报、周报、月报、leaderboard.html、apps.html）
├── fetch_leaderboard.py # 抓取 AI HOT 排行榜 → data/leaderboard.json（失败保留旧数据，非 0 退出不阻塞）
├── fetch_a16z_apps.py # 抓取 a16z Top 100 Gen AI Consumer Apps → data/a16z-apps.json（每周；失败保留旧数据）
├── deploy_surge.sh     # 把 public/ 部署到 fde-news.surge.sh（依赖 .surge.env）
├── .surge.env         # Surge 凭据（SURGE_TOKEN，敏感，勿外传；不入库，模板见 .surge.env.example）
├── .dingtalk.env      # 钉钉机器人 webhook（敏感，勿外传；不入库，模板见 .dingtalk.env.example）
├── push_dingtalk.py   # 钉钉机器人推送脚本（单条链接版，webhook 从环境变量或 .dingtalk.env 读取）
├── reports/           # 每日产出，YYYY-MM-DD.md
│   ├── weekly/        # 周报，YYYY-Www.md（如 2026-W45）
│   └── monthly/       # 月报，YYYY-MM.md
├── archive/           # 超出保留期的源文件归档（移动而非删除）
│   ├── daily/         # 超出最近 1 个月的日报，YYYY-MM-DD.md
│   └── monthly/       # 超出最近 6 个月的月报，YYYY-MM.md
├── data/              # leaderboard.json、a16z-apps.json（最新）及各自快照与 status
└── public/            # 构建产物：index.html + data/r/<date>.html + data/search.json + reports/<date>.html + weekly.html + weekly/<key>.html + monthly.html + monthly/<key>.html + leaderboard.html + apps.html
```

## 运行机制

由 WorkBuddy 自动化（recurring, 每日 8:30）驱动：

1. 联网检索最近 7 天（重点当天）八个方向资讯；
2. 过滤低质内容，优先官方博客 / 发布说明 / 权威媒体；
3. 按 `template.md` 生成中文早报，落盘 `reports/YYYY-MM-DD.md`；
4. 运行 `python3 fetch_leaderboard.py`（抓 aihot.news/leaderboard，失败不阻塞、保留上次数据），再运行 `python3 fetch_a16z_apps.py --max-age 604800`（a16z 应用百强，距上次成功不足 7 天则跳过；失败不阻塞），然后 `python3 build_site.py`，编译为 `public/` 静态站点（含 `/leaderboard.html` 与 `/apps.html`）；
5. 运行 `bash deploy_surge.sh`（脚本内以 `--max-age 3600` 兜底抓排行榜与热点，并以 `--max-age 604800` 兜底抓 a16z 应用榜，未过期则跳过），发布到 `fde-news.surge.sh`，分享链接恒为 `https://fde-news.surge.sh`；
6. 运行 `python3 push_dingtalk.py reports/YYYY-MM-DD.md https://fde-news.surge.sh`，向钉钉推送**单条**链接消息。


## 周报与月报

- **周报**：覆盖上一 ISO 周（周一至周日），在随后周一约 10:00（Asia/Shanghai）生成 `reports/weekly/YYYY-Www.md`，构建后发布到 `https://fde-news.surge.sh/weekly.html` 与 `/weekly/YYYY-Www.html`。
- **月报**：覆盖上一历月，在每月 1 日约 10:30（Asia/Shanghai）生成 `reports/monthly/YYYY-MM.md`，发布到 `/monthly.html` 与 `/monthly/YYYY-MM.html`。
- 内容从窗口内日报精选，不倾倒全部条目；窗口内缺某日日报则在编辑说明注明并继续，不补造。
- **不推钉钉**：周报/月报任务禁止运行 `push_dingtalk.py`。日报钉钉推送流程不变，也不由周报/月报任务触发。
- 执行说明见 `PROMPT-weekly.md`、`PROMPT-monthly.md`。仅构建：`python3 build_site.py`；部署且跳过榜单重抓：`SKIP_LEADERBOARD_FETCH=1 SKIP_HOT_FETCH=1 SKIP_APPS_FETCH=1 bash deploy_surge.sh`。

## 保留规则（2026-12-10 起）

按用户要求：**每天早报只保留最新一个月，月度汇总保留半年。** 由 `build_site.py` 在每次构建开始时自动执行，按 **Asia/Shanghai 当天**滚动计算：

| 类型 | 保留窗口 | 超出窗口的处理 |
| --- | --- | --- |
| 每日早报 `reports/YYYY-MM-DD.md` | 日期 >= 今天减 1 个日历月（含） | 移到 `archive/daily/`，站点不再发布该日报页 |
| 月度汇总 `reports/monthly/YYYY-MM.md` | 月份 >= 今天所在月往前推 6 个日历月 | 移到 `archive/monthly/`，站点不再发布该月报页 |
| 周报 `reports/weekly/YYYY-Www.md` | 不限 | 不处理 |

- 例：2026-12-10 当天，日报保留 >= 2026-11-10，月报保留 >= 2026-06。
- 源文件只移动、不删除；构建产物 `public/reports/<date>.html`、`public/data/r/<date>.html` 中超出窗口的页面会被清理，首页归档树与搜索索引 `public/data/search.json` 也不再包含这些日期。
- 周报 / 月报里的「见日报：YYYY-MM-DD」：对应日报页已下线的日期渲染为纯文本，仍发布的日期继续可点。
- 月报 / 周报生成时读取窗口内日报，要同时查 `reports/` 与 `archive/daily/`（见 `PROMPT-monthly.md`、`PROMPT-weekly.md`）。

## 调整方式

- 改推送时间：编辑自动化 `rrule` 的 `BYHOUR` / `BYMINUTE`；
- 改覆盖方向：编辑 `PROMPT.md` 与 `template.md` 后同步更新自动化 prompt；改周报/月报则编辑 `PROMPT-weekly.md` / `PROMPT-monthly.md` 与对应模板；
- 改钉钉 webhook：编辑项目内 `.dingtalk.env`（或设置环境变量 `DINGTALK_WEBHOOKS` / `DINGTALK_WEBHOOK_1..N`，环境变量优先）；
- 改发布域名：编辑 `deploy_surge.sh` 的 `DOMAIN`（同时改 `.surge.env` 无需改）；
- 仅本地预览网页：`python3 build_site.py` 后 `python3 -m http.server -d public 8000` 再打开 http://localhost:8000/（直接双击 file:// 打开时历史期/搜索的按需加载会被浏览器拦截，切换期数会降级跳到轻量页）；
- 模型排行榜：`python3 fetch_leaderboard.py` 手动重抓（退出码 0 成功 / 1 综合榜失败保留旧数据 / 2 部分榜单沿用旧数据），页面 `https://fde-news.surge.sh/leaderboard.html`；数据来源 AI HOT（aihot.news 无公开榜单 API，脚本解码其 React Router `.data` 端点，失败回退 HTML 内嵌数据）；部署时跳过抓取：`SKIP_LEADERBOARD_FETCH=1 bash deploy_surge.sh`；
- AI应用百强：`python3 fetch_a16z_apps.py`（或 `--max-age 604800`，7 天内成功过则跳过）。页面 `https://fde-news.surge.sh/apps.html`；数据来自 a16z Top 100 Gen AI Consumer Apps（名次在官方榜单图里，脚本按图片校验后写入，不编造流量数字）；失败保留旧数据。部署时跳过：`SKIP_APPS_FETCH=1`；
- 暂停/恢复：在自动化列表中切换状态。
