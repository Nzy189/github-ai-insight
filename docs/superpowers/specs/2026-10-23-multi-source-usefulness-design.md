# 多源发现 + 有用性评分重构 — 设计文档

> 日期: 2026-10-23 | 状态: 已确认（方案 A）
> 前置讨论: 用户痛点「找到的项目可能好，但没什么用」；确认「有用」= 求职/做方案有参考价值 + 开阔技术视野；X 信号用免费存档替代

---

## 一、问题定义

现有系统是「热度探测器」，不是「有用项目探测器」。三个病灶：

1. **信号源偏围观**：仅 GitHub Search（topic:ai/llm + star），抓到的大量是炫技 demo、论文复现、新闻型 stunt
2. **评分奖励「好但没用」**：popularity 25% 奖励热度；problem_solving 30% 奖励「听起来厉害」；utility 靠读 README 打分，demo 的 README 恰恰写得最漂亮。实证：kimi-k3-in-c（utility=40）靠 problem_solving 95 + popularity 90 赢得推送
3. **零客观使用信号**：release、贡献者、issue 活跃度、fork/star 比——GitHub API 免费可得的信号一个没用

## 二、目标

每天推的项目对「Applied AI / Solution 方向的从业者」真正有用：
- **职业参考价值**：能写进简历、面试能聊、做方案能借鉴架构
- **视野价值**：行业值得知道的动态、新范式、重要发布

非目标（明确退场）：NAS 可用性不再是评分维度（保留为报告中的中性部署信息）；不做 X 付费 API。

## 三、发现层：2 通道 → 4 通道

| 通道 | 来源 | 抓什么 | 成本 |
|---|---|---|---|
| 新生（现有） | GitHub Search | 3 天内新项目 ≥10 星 | 不变 |
| 新星（现有） | GitHub Search | 90 天内 ≥500 星 | 不变 |
| 人类精选（新） | GitHubDaily 仓库存档 + HelloGitHub 月刊 + 阮一峰周刊 | 解析 markdown 提取近期推荐的 repo | ~3 请求/天，免费 |
| 社区验证（新） | HN Algolia API | 近 7 天、≥10 分、链接指向 github.com 的故事 | 1-2 请求/天，免费无鉴权 |

- 人类精选 = X 信号的免费等价物（GitHubDaily 是 X 上最知名的 GitHub 推荐账号，推荐全量归档在 GitHub 仓库）
- 四通道交替取样（复用现有 `_interleave`），跨通道去重
- 每条候选记录发现来源（`source`），推送时展示「来自哪里、被谁验证过」

## 四、评分层：维度重构

| 旧维度 | 新维度 | 权重 | 来源 |
|---|---|---|---|
| 实用性 35% | career_value 职业参考价值 | 30% | LLM |
| 解决问题 30% | awareness 视野价值 | 25% | LLM |
| 受欢迎程度 25% | maturity 成熟度 | 25% | **确定性公式（GitHub 客观数据）** |
| NAS 可用性 10% | utility 功能完整度 | 20% | LLM |

### 4.1 maturity：确定性公式，不靠 LLM 猜

输入（搜索 API 已返回的零成本字段 + 每候选 2 次额外请求）：
- `pushed_at` 新旧（维护信号）
- 贡献者数（协作信号，GET /contributors，1 次请求）
- release 有无与新旧（发布信号，GET /releases/latest，1 次请求）
- fork/star 比 + open_issues（使用信号，已有字段）

分段打分后加权：维护 35% + 协作 25% + 发布 20% + 使用 20%。
**新生项目的天然保护**：3 天项目 pushed_at 必新（维护 100），但贡献者少、无 release——公式按项目年龄归一化，新生项目落在中性 ~50，成熟工具（如 genoffice 型）可达 85+。新生通道候选主要靠 career_value + awareness（合计 55%）竞争，不会被 maturity 压死。

### 4.2 外部验证 bonus（不是基础分）

- HN 入选（≥10 分）：总分 +5，标注讨论热度
- 人类精选入选：总分 +5
- 多源同时命中：全部累加，上限 +10
- 逻辑：外部世界验证过才加分；「被 GitHub 围观」本身不加分（star 已折算进 maturity）

### 4.3 project_type 标签（替代一票否决）

LLM 输出 `project_type`：`tool`（能装来用）/ `framework`（开发框架）/ `demo_stunt`（炫技演示）/ `learning_resource`（教程/清单/复现）/ `platform`（平台级服务）。

- **不否决**：demo_stunt 在 career_value 上自然低分，赢不了真工具——但视野类内容的价值保留在标签里，用户可自行判断
- 报告页明示类型徽章
- 「老掉牙」否决位（obsolete）原样保留，两者独立

### 4.4 prompt 人设更换

- 旧：「为自托管 NAS 用户评估」
- 新：「为 Applied AI / Solution 方向的从业者（云与 AI 交付背景）评估」
- career_value 判据：能否作为方案素材/架构参考/简历项目/面试话题
- awareness 判据：是否值得知道的行业动态/新范式/重要发布
- maturity 的客观数据（贡献者/release/提交时间）作为事实喂进 prompt，供 LLM 评估其他维度时参考
- 发现来源（HN xx 分 / GitHubDaily 精选）也喂进 prompt

## 五、数据与展示

### 5.1 DB 迁移（增量列，沿用 MIGRATIONS 模式）
- `source`：发现通道（newborn/rising/curated/hn）
- `project_type`：类型标签
- `external_signals`：JSON（hn_points、hn_comments、curated_by 等）

### 5.2 报告页
- 评分条标签换为：职业参考价值 / 视野价值 / 成熟度 / 功能完整度
- 新增「发现来源」行：如「Hacker News 328 分讨论 · GitHubDaily 精选」
- project_type 徽章（tool/framework/demo_stunt/learning_resource/platform）
- tldr.fit（部署事实）保留为中性信息

### 5.3 配置新增
- `CURATED_ENABLED`（默认 true）、`CURATED_DAYS`（默认 30，只取近期推荐）
- `HN_ENABLED`（默认 true）、`HN_DAYS`（默认 7）、`HN_MIN_POINTS`（默认 10）
- `MATURITY_*` 不进配置：公式硬编码，避免配置面膨胀

## 六、降级策略（沿用现有哲学）

| 故障 | 行为 |
|---|---|
| GitHubDaily/HelloGitHub/周刊解析失败 | 跳过该源，日志告警，其余通道照常 |
| HN API 失败 | 跳过该通道 |
| release/contributors 请求失败 | maturity 用已有字段（pushed_at/fork 比）计算，缺的项取中性分 |
| 全部通道失败 | 上报错误（复用现有「全部失败必须上报」逻辑） |

## 七、测试策略

- 现有 286 测试中涉及旧维度名的全部更新（utility 保留、problem_solving/popularity/nas_usability 退场）
- maturity 公式：新生项目中性保护、成熟工具高分、字段缺失降级——三类用例
- 解析器：GitHubDaily/HN 用固定样本 fixture 测试（真实响应存档）
- 端到端：mock 模式跑通 4 通道 → 分析 → 选优 → 报告

## 八、待实测验证项（网络恢复后）

1. HN Algolia API 真实返回结构（search_by_date + numericFilters 日期过滤）
2. GitHubDaily 仓库当前文件组织与 markdown 格式
3. HelloGitHub 月刊当前格式
4. 阮一峰周刊 markdown 格式
5. GitHub /releases/latest 与 /contributors 响应（含 404 = 无 release 的处理）

## 九、成功标准

用新逻辑回放历史候选：kimi-k3-in-c 不再赢过 genoffice；新推送项目中「看完想点进去细看」的比例明显上升；每条推送都能回答「谁验证过它」。
