# GitHub AI Insight

[English](README_EN.md) | **简体中文**

> 部署在 NAS 上的 Docker 自动化服务。每天定时从 GitHub 趋势、Hacker News 讨论、
> 人类精选清单（GitHubDaily / HelloGitHub / 阮一峰周刊）四条通道发现 AI/LLM 开源项目，
> 通过 LLM 深度分析 + GitHub 客观数据打分，选出当日最高分项目，
> 生成暗色主题 HTML 报告，并推送企业微信群机器人。

需求见 [GitHub-AI-Insight-PRD.md](GitHub-AI-Insight-PRD.md)，视觉规范见 [DESIGN.md](DESIGN.md)。

---

## 快速开始

**先本地跑通，再上 NAS。** 本地验证不需要任何 API Key：

```bash
python -m pip install -r requirements-dev.txt
python main.py --now --mock --open
```

完整的本地测试方案见 **[LOCAL_TESTING.md](LOCAL_TESTING.md)**，
NAS 上线步骤见 **[DEPLOY.md](DEPLOY.md)**（极空间 + Tailscale）。

正式部署：

```bash
cp .env.example .env
docker compose up -d
```

**改配置（换模型 / 换 API / 改推送地址）**：编辑 `.env`，然后

```bash
docker compose restart
```

`.env` 是以**文件**形式挂进容器的，应用在进程启动时读它，所以 `restart` 就能生效
——不需要 `up -d` 重建。唯一的例外是 `TIMEZONE` / `PUID` / `PGID` / `HTTP_PORT`
这四项（它们要在进程起来之前生效），改这些仍需 `docker compose up -d`。

改完看一眼日志确认新配置可用：

```bash
docker compose logs -f --tail 30
```

启动时会自动发一次最小 LLM 请求做自检，日志里出现 `启动自检通过 ✓` 就说明
新模型能用；配错了会直接打出错误原因，不用等到第二天收到一条全降级的日报。

---

## 工作流

```
四通道发现        →  SQLite 去重  →  客观信号  →  LLM 分析打分  →  选出最高分  →  HTML + 企微 + 归档
新生 + 新星          full_name      贡献者/release   结构化 JSON      今日候选 ∪ 候补池
人类精选 + HN 社区    已推送则跳过    （成熟度公式）   三维 + 类型标签   （含外部验证加分）
四通道交替取样
```

**评分权重**：职业参考价值 30% · 视野价值 25% · 成熟度 25% · 功能完整度 20%

### 四条发现通道

GitHub Search 只能按 `created` 过滤，**没有「最近涨星快」这个条件**。只靠一条窄窗口通道，
两个月前创建、如今上万星的项目永远不会进候选 —— 它早就滑出窗口了，不是排名靠后，是压根查不到。
而只靠 GitHub 趋势，抓到的又大量是围观出来的炫技 demo。所以一共四条互补的通道：

| 通道 | 来源 | 抓的是 | 成本 |
|---|---|---|---|
| 新生 | `created:>=SEARCH_DAYS 天 stars:>=MIN_STARS` | 刚出生的 | GitHub API |
| 新星 | `created:>=RISING_DAYS 天 stars:>=RISING_MIN_STARS` | 已被市场验证、但我们错过了的 | GitHub API |
| 人类精选 | GitHubDaily / HelloGitHub / 阮一峰周刊的推荐存档 | 人类编辑选过的 | 免费无鉴权 |
| 社区验证 | HN Algolia API（近 `HN_DAYS` 天 ≥`HN_MIN_POINTS` 分的 GitHub 帖） | 从业者真讨论过的 | 免费无鉴权 |

- **人类精选**就是 X 信号的免费等价物：GitHubDaily 是 X 上最知名的 GitHub 推荐账号之一，
  推荐全量归档在 GitHub 仓库里，解析 markdown 即得
- **社区验证**的 points + 评论数是「有人真拿它说事」的证据，与 GitHub 的围观式热度是两回事
- 四通道**交替取样**，不是合并后按 star 排序 —— 排序会让高星巨头永久压制其他通道
- 同一仓库被多条通道命中是更强的验证信号：外部信号合并，报告页展示全部来源

### 「有用」怎么判定

「有用」= 对 Applied AI / Solution 方向从业者的**职业参考价值**（能否写进简历、
面试能聊、做方案能借鉴）+ **视野价值**（是否值得知道的行业动态）。四维评分：

| 维度 | 权重 | 谁打的分 |
|---|---|---|
| 职业参考价值 | 30% | LLM（人设：AI 解决方案架构师） |
| 视野价值 | 25% | LLM |
| 成熟度 | 25% | **确定性公式**：贡献者数 / release 新旧 / 提交时间 / fork-star 比 |
| 功能完整度 | 20% | LLM |

关键设计：

- **成熟度不靠 LLM 猜**。demo 项目的 README 往往写得最漂亮，LLM 读 README 判「成熟」
  会被骗；release、贡献者这些 GitHub API 免费可得的硬证据伪造不出来。炫技项目
  停更几个月后，这一维会如实掉下去
- **热度不是独立加分项**。star 折算进成熟度；HN 入选 / 精选收录是额外 **+5 分/源**
  的验证加分（上限 +10）—— 外部世界验证过才加分，「被围观」本身不加分
- **demo/stunt 不否决，打标签**。LLM 输出 `project_type`（工具/框架/炫技演示/学习资源/
  平台服务），报告页明示。炫技项目在职业参考价值上自然拿低分，赢不了真工具 ——
  但它的视野价值保留在标签里，读者自行判断
- **NAS 可用性退场**。它不再是评分维度，降级为报告里的中性部署信息（tldr 的「我能用吗」）

### 老掉牙一票否决

放宽时间窗口的代价是：星数榜深处全是停更多年的高星项目 —— awesome 清单、论文合集、
被取代的旧框架。它们在「受欢迎程度」那 25% 上还能拿满分。

因此在四维评分之外加了一个**否决位**（不是加权维度 —— 加权意味着一个死仓库仍可靠其他三项赢）：

- **硬过滤**：仓库 `archived` 为真，在去重前就丢掉，不花 LLM 的钱去问
- **模型判定**：LLM 在同一次调用里返回 `obsolete` 布尔值与理由。判 true 的条件是
  「已被更主流项目取代且说得出取代者」「只支持已停维护的技术栈」「本质是教程/清单/作业」
  「已归档或作者建议改用别的项目」

防误杀是这部分的重点：字段缺失、解析失败、走降级**一律判 false**；
prompt 里明写「你没听过它 ≠ 过时」（模型有知识截止时间，而本系统的价值恰恰是推送它没听过的东西）
和「成熟 ≠ 过时」。被否决的项目单独记为 `obsolete` 状态，便于事后审计误杀。

### 候补池

每天分析 5 个只推 1 个，落选的 4 个过了 GitHub 搜索窗口（`SEARCH_DAYS` 天）就再也不会出现在
候选里 —— 但它们的完整分析结果留在了库里。**选题时取「今日候选 ∪ 候补池」的全局最高分**：

```
第 1 天  85 / 84 / 83  →  推 85，84 和 83 进候补池
第 5 天  72 / 28 / 79  →  今天最高 79 打不过候补池里的 84  →  推 84
```

推过的项目立刻出池，候补池按分数从高到低自然排空。取用候补项目**不重新调用 LLM**
（分析结果现成），只花一次 GitHub 请求确认仓库还在，报告页顶部会标注「往期精选」。

今日候选为空时也会先看候补池，两边都空才回到「空结果策略」。

### 项目状态

抓取时会排除库里见过的一切 —— 已有分析结果的项目不再重复调用 LLM。

| 状态 | 含义 | 会被重新抓取 | 参与候补池竞争 |
|---|---|---|---|
| `pushed` | 已推送 | 否 | 否 |
| `degraded` | 用降级数据推送过 | 否 | 否 |
| `skipped` | 分析过、落选 | 否 | **是** |
| `failed` | 推送失败，未送达 | 否 | **是** |
| `rejected` | 低于 `REJECT_BELOW` | 否 | 否 |
| `obsolete` | 判定为老掉牙，一票否决 | 否 | 否 |
| `retry` | 分析失败，值得再试 | **是** | 否 |

`retry` 是唯一会被重新抓回来分析的状态：降级时的 50 分是占位值，不代表项目差，
不该因为一次网络抖动就永久拉黑一个项目。

全场最高分（含候补池）低于 `REJECT_BELOW` 时**当天不推送** —— 宁可安静一天，
也不推垃圾。

---

## 命令行

```bash
python main.py                      # 常驻：定时调度 + 报告 HTTP 服务
python main.py --now                # 立即执行一次
python main.py --now --mock         # 本地假数据跑通全链路（零网络）
python main.py --now --dry-run      # 真实分析但不推送企微
python main.py --now --open         # 执行完用浏览器打开报告
python main.py --serve              # 只启动报告 HTTP 服务
python main.py --show-config        # 查看当前配置（密钥脱敏）
python main.py --test-llm           # 验证 LLM Key / 地址 / 模型是否可用
python main.py --list               # 查看数据库最近记录
python main.py --backfill-categories  # 给存量记录补业务分类（升级后跑一次，幂等）
```

容器里同样可用，换模型后手动验一下：

```bash
docker compose exec github-ai-insight python main.py --test-llm
docker compose exec github-ai-insight python main.py --show-config
docker compose exec github-ai-insight python main.py --now   # 立刻跑一次，不等定时
```

覆盖 `.env` 的临时参数（优先级更高）：

```bash
python main.py --now --model claude-sonnet-4-5 --candidates 10 --days 7
```

---

## 配置

全部通过 `.env` 加载，模板见 [.env.example](.env.example)。关键项：

| 变量 | 必填 | 默认 | 说明 |
|------|------|------|------|
| `LLM_API_KEY` | 是 | — | 不填则全部降级为 GitHub 元数据摘要 |
| `LLM_BASE_URL` | 是 | `https://api.openai.com/v1` | OpenAI 兼容端点，`.env.example` 里有 6 组服务商预设 |
| `LLM_MODEL` | 是 | `gpt-4o` | 模型名；可写一组 `a,b,c` 或 `["a","b"]`，某个返回 403（额度用完）就自动换下一个，并记入 `data/exhausted_models.json`，以后的运行直接跳过 |
| `LLM_PROVIDER` | 否 | `openai` | `openai` 或 `anthropic` |
| `GITHUB_TOKEN` | 否 | 空 | 不填走匿名，60 次/小时 |
| `WECHAT_WEBHOOK_URL` | 否 | 空 | 不填则跳过推送 |
| `REPORT_BASE_URL` | 否 | `http://localhost:8080/reports` | **必须是手机在任何网络下都能访问的地址**，见 [DEPLOY.md](DEPLOY.md) |
| `EXECUTION_TIME` | 否 | `12:00` | 按 `TIMEZONE` 解释 |
| `TIMEZONE` | 否 | `Asia/Dubai` | |
| `CANDIDATE_COUNT` | 否 | `5` | 初筛候选数 |
| `SEARCH_DAYS` | 否 | `3` | 搜索近 N 天。`.env.example` 里给的是 `15` —— 3 天实测太窄，常抓不满候选 |
| `MIN_STARS` | 否 | `10` | Star 门槛 |
| `RISING_ENABLED` | 否 | `true` | 是否启用「新星」通道 |
| `RISING_DAYS` | 否 | `90` | 新星通道的时间窗口 |
| `RISING_MIN_STARS` | 否 | `500` | 新星通道的 Star 门槛 |
| `CURATED_ENABLED` | 否 | `true` | 是否启用「人类精选」通道 |
| `CURATED_DAYS` | 否 | `30` | 精选通道只看近 N 天内有更新的推荐文件 |
| `HN_ENABLED` | 否 | `true` | 是否启用「社区验证」通道 |
| `HN_DAYS` | 否 | `7` | HN 通道的时间窗口 |
| `HN_MIN_POINTS` | 否 | `10` | HN 帖子的分数门槛 |
| `REJECT_BELOW` | 否 | `65` | 低于此分直接淘汰，不进候补池 |
| `NOTIFY_EMPTY` | 否 | `false` | 无候选时是否推送 |
| `DATA_DIR` | 否 | `./data` | |
| `LOG_LEVEL` | 否 | `INFO` | |

---

## 文件结构

```
├── config.py              配置加载与校验（pydantic-settings）
├── models.py              领域模型：Repo / Analysis / Scores / Tldr / AnalyzedProject
├── db.py                  SQLite 建表、去重、UPSERT
├── github_client.py       Search API + README + 仓库元数据 + 客观信号
├── sources_hn.py          「社区验证」通道：HN Algolia API
├── sources_curated.py     「人类精选」通道：推荐存档解析
├── maturity.py            成熟度确定性公式（贡献者/release/提交/fork 比）
├── ai_analyzer.py         LLM 调用 + JSON 解析 + 打分 + 降级
├── model_quota.py         已用完额度（403）的模型记录，跨运行跳过
├── report_generator.py    Jinja2 渲染 HTML + Markdown 归档
├── wechat_notifier.py     企微消息构建与发送
├── report_server.py       内置 HTTP 服务（/reports 与 /health）
├── main.py                流程编排 + APScheduler + CLI
├── mock_data.py           本地测试假数据与假客户端
├── templates/
│   └── report.html.j2     自包含暗色报告模板
├── tests/                 347 个单元与端到端测试
├── scripts/               本地一键验证脚本
├── Dockerfile
├── docker-entrypoint.sh   PUID/PGID 降权（NAS 权限适配）
└── docker-compose.yml
```

数据产物：

```
data/
├── github_ai_insight.db          # WAL 模式；候补池的权威副本
├── exhausted_models.json         # 403 过的模型，之后自动跳过；删条目即恢复
├── reports/YYYY-MM-DD-{owner}_{repo}.html
└── archive/
    ├── YYYY-MM/…md               # 推送过的项目
    └── backlog/YYYY-MM/…md       # 落选项目（候补池的文本副本）
```

---

## 降级策略

任何外部依赖故障都不会中断流程，也不会让容器退出：

| 故障 | 行为 |
|------|------|
| LLM 超时 / 网络错误 | 重试 2 次（5s、15s），仍失败则降级 |
| LLM 返回非 JSON | 用 GitHub description 兜底，评分置 50，标 `degraded` |
| LLM Key 无效 / 余额不足 | 不重试，直接降级并在日志告警 |
| GitHub 速率限制 | 读 `X-RateLimit-Reset` 等待后重试；超 5 分钟则放弃本次 |
| GitHub Token 无效 | 自动降级为匿名请求继续 |
| HN / 精选通道失败 | 跳过该通道，其余通道照常供候选；全部通道失败才上报 |
| release / 贡献者请求失败 | 成熟度按已有字段计算，缺失项取中性分 |
| 企微推送失败 | 重试 3 次（间隔 10s）；报告与归档照常生成 |
| 企微未配置 | 跳过推送，项目标记 `skipped`，配好后仍会推送 |
| 当日新项目分数都不高 | 从候补池取历史最高分项目顶上（不重新调 LLM） |
| 候补项目的仓库已删除 | 跳过它，回落到当日胜出者 |
| 去重后无候选 | 先看候补池；两边都空才静默跳过（`NOTIFY_EMPTY=true` 时推送"今日无新发现"） |

降级产生的报告页顶部会显示橙色虚线警告横幅。

---

## 报告页

### 报告索引（首页）

报告越攒越多后，一个平铺长列表没法反复查阅。索引页按**业务分类**组织，三层浏览：

0. **运行概况**（首页最上方）：以库里最早一条记录的日期为第 1 天，显示第几天、已运行天数、
   推送项目数、有/没推送的天数、推送率（有推送的天数 ÷ 已运行天数；今天还没跑时不计入），
   以及最近三天每天的情况（推了哪个 / 没推送的原因 / 没运行）。每次流水线运行开始时在
   `runs` 表落一笔、结束后补全（dry-run 不记）；有这张表之前的日子按项目记录推算。
   「今天」按定时点（`EXECUTION_TIME`，默认 12:00）判断：没到点显示「还没到点」，
   正在跑显示「正在运行」，过点没跑显示「到点没跑」——服务晚于定时点才启动时明确写
   「错过了今天」及补跑方法；开始了却一直没结束的显示「运行中断」
1. **首页**：分类卡片（每类显示份数）+ 最近 10 份报告 + 折叠的候补池
2. **分类页** `/?cat=<分类>`：该类全部报告，按月从新到旧分组，顶部搜索框即时过滤
3. **报告原文**：自包含单文件 HTML

八个业务分类（键存库、中文仅展示）：模型与推理 / AI 编程工具 / 智能体与自动化 /
知识库与文档 / 自托管与 NAS / 内容与营销 / 学习资源 / 其他。分类由 LLM 在分析时
按项目实质自动判定（提示词见 `categories.py`），与 `project_type`（形态标签）正交。
升级到分类版本后，对存量记录跑一次
`docker compose exec github-ai-insight python main.py --backfill-categories`
即可归位；没回填的记录显示在「其他」下，不影响使用。

### 单份报告

自包含单文件 HTML，**零外部请求**（无 CDN、无外链字体、无 JS），断网可正常浏览。

- 暗色主题，背景 `#0A0A0B`，卡片 `#111113`
- 移动端优先：< 640px 单列堆叠，触摸目标 ≥ 44px
- 评分环 SVG 渐变（绿/黄/红三段）+ 四维进度条
- `@media print` 切白底黑字便于存档
- `prefers-reduced-motion` 关闭动画
- LLM 输出先做 HTML 转义，再用白名单扩展渲染 Markdown（显式排除 `attr_list`，
  否则 `{: onclick=... }` 语法能绕过转义给标签塞事件属性）

访问：`http://{Tailscale_IP}:8080/reports`（见 [DEPLOY.md](DEPLOY.md)）

---

## NAS 部署注意

1. `PUID` / `PGID` 改成 NAS 上 `id` 命令的实际输出，否则 `./data` 写不进去
2. `REPORT_BASE_URL` 用 Tailscale IP —— 局域网 IP 只在连家里 WiFi 时有效，
   用流量点开仍是死链。内置 HTTP 服务基于 Python `http.server` 且无鉴权，
   不应直接暴露公网
3. `TZ` 与 `TIMEZONE` 保持一致
4. 健康检查探测 SQLite 可连接性，`docker compose ps` 显示 `healthy` 即正常

### SQLite 在 NAS 上的三条注意

1. **`DATA_DIR` 必须是 NAS 本地路径，不能指向 SMB / NFS 挂载点。**
   数据库以 WAL 模式运行（NAS 断电时的恢复能力远好于默认 journal），
   而 WAL 在网络文件系统上不工作。启动日志里如果出现
   `无法启用 WAL` 的告警，说明路径落在了网络挂载上。
2. **别在容器运行时用 GUI 工具从电脑打开这个 `.db` 文件。**
   SQLite 在 SMB 上的文件锁是坏的，边写边开有损坏风险。
   要看数据用 `python main.py --list`，或先 `docker compose stop`。
3. **这个库是候补池的权威副本，值得纳入备份。**
   落选项目只存在于数据库里（`archive/backlog/` 下有文本副本可供人工恢复，
   但没有自动导入功能）。丢了库 = 丢了整个候补池。
