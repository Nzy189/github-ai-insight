"""领域数据模型 — 各模块之间传递的统一结构。

刻意用 dataclass 而非 pydantic：这些对象只在进程内流转，
校验发生在边界（config / ai_analyzer 的 JSON 解析）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from config import SCORE_WEIGHTS

Difficulty = Literal["low", "medium", "high"]
# 项目类型：区分「能拿来用」和「只能围观」
ProjectType = Literal[
    "tool",             # 能装来用的成品工具
    "framework",        # 供开发者构建的框架/库
    "demo_stunt",       # 炫技演示 / 概念验证 / 复现，围观价值大于使用价值
    "learning_resource",# 教程、清单、课程、面试题集
    "platform",         # 平台级服务（通常要集群 / 商业组件才跑得起来）
]
# 发现通道标识，与报告页「发现来源」展示对应
Source = Literal["newborn", "rising", "curated", "hn"]
Status = Literal[
    "pushed",    # 已推送
    "degraded",  # 用降级数据推送过（用户已经收到了，不再重复）
    "failed",    # 推送失败，留在候补池等下次
    "skipped",   # 分析过、落选，进候补池
    "rejected",  # 分析过、低于阈值，永不参与也不再抓
    "obsolete",  # 判定为老掉牙，一票否决。与 rejected 分开存，便于事后审计误杀
    "retry",     # 分析失败，允许下次重新抓来分析
]


SOURCE_LABELS_CN: dict[str, str] = {
    "newborn": "GitHub 新项目",
    "rising": "GitHub 晚熟项目",
    "curated": "人类精选清单",
    "hn": "Hacker News",
}


def source_display(repo: "Repo") -> str:
    """「发现来源」的人类可读展示 —— 回答「谁发现的它、谁验证过它」。

    有外部验证信号（HN 讨论 / 精选收录）时优先展示它们，
    这比「GitHub 搜索找到的」有信息量得多。
    """
    parts: list[str] = []
    sig = repo.external_signals
    if sig.get("hn_points"):
        parts.append(f"Hacker News {sig['hn_points']} 分讨论")
    if sig.get("curated_by"):
        parts.append(f"精选收录：{sig['curated_by']}")
    if not parts:
        parts.append(SOURCE_LABELS_CN.get(repo.source, "GitHub 搜索"))
    return " · ".join(parts)


@dataclass(slots=True)
class Repo:
    """GitHub Search API 返回的仓库元数据。"""

    full_name: str
    html_url: str
    description: str = ""
    language: str = ""
    topics: list[str] = field(default_factory=list)
    stars: int = 0
    forks: int = 0
    open_issues: int = 0
    created_at: str = ""
    pushed_at: str = ""
    owner: str = ""
    readme: str = ""
    # 作者本人已把仓库归档 —— 唯一无需模型判断的「老掉牙」硬信号。
    archived: bool = False
    # 发现通道（newborn/rising/curated/hn）。同一仓库被多条通道命中时
    # 取首个通道，外部信号合并进 external_signals。
    source: str = ""
    # 外部验证信号：hn_points / hn_comments / hn_title / curated_by。
    # 「被 GitHub 围观」不算 —— star 已折算进成熟度；这里只存
    # 人类编辑精选、社区讨论这类「有人真拿它说事」的证据。
    external_signals: dict[str, Any] = field(default_factory=dict)

    @property
    def slug(self) -> str:
        """文件名安全的仓库标识: owner_repo。"""
        return self.full_name.replace("/", "_")

    @property
    def repo_name(self) -> str:
        return self.full_name.split("/")[-1]

    @classmethod
    def from_db_row(cls, row: dict[str, Any]) -> "Repo":
        """从 projects 表的一行还原 Repo —— 候补池取用时走这条路。

        只还原推送与渲染需要的字段；fork/issue 数当时没存，留默认值。
        """
        try:
            topics = json.loads(row.get("topics") or "[]")
        except (json.JSONDecodeError, TypeError):
            topics = []
        full_name = row.get("repo_name") or ""
        try:
            external = json.loads(row.get("external_signals") or "{}")
        except (json.JSONDecodeError, TypeError):
            external = {}
        return cls(
            full_name=full_name,
            html_url=row.get("repo_url") or f"https://github.com/{full_name}",
            description=row.get("description") or "",
            language=row.get("language") or "",
            topics=topics if isinstance(topics, list) else [],
            stars=int(row.get("stars") or 0),
            forks=int(row.get("forks") or 0),
            open_issues=int(row.get("open_issues") or 0),
            created_at=str(row.get("repo_created_at") or ""),
            pushed_at=str(row.get("repo_pushed_at") or ""),
            owner=full_name.split("/")[0] if "/" in full_name else "",
            source=str(row.get("source") or ""),
            external_signals=external if isinstance(external, dict) else {},
        )

    @classmethod
    def from_api(cls, item: dict[str, Any]) -> "Repo":
        owner = (item.get("owner") or {}).get("login", "")
        return cls(
            full_name=item.get("full_name", ""),
            html_url=item.get("html_url", ""),
            description=item.get("description") or "",
            language=item.get("language") or "",
            topics=list(item.get("topics") or []),
            stars=int(item.get("stargazers_count") or 0),
            forks=int(item.get("forks_count") or 0),
            open_issues=int(item.get("open_issues_count") or 0),
            created_at=item.get("created_at") or "",
            pushed_at=item.get("pushed_at") or "",
            owner=owner,
            archived=bool(item.get("archived")),
        )


@dataclass(slots=True)
class Scores:
    """四维评分。maturity 由确定性公式计算（maturity.py），
    其余三维由 LLM 判断 —— 各管各的，不互相兜底。"""

    career_value: int = 50
    awareness: int = 50
    maturity: int = 50
    utility: int = 50

    def as_dict(self) -> dict[str, int]:
        return {
            "career_value": self.career_value,
            "awareness": self.awareness,
            "maturity": self.maturity,
            "utility": self.utility,
        }

    @property
    def total(self) -> float:
        """加权总分（PRD §3.2），保留 1 位小数。"""
        raw = sum(getattr(self, k) * w for k, w in SCORE_WEIGHTS.items())
        return round(raw, 1)


@dataclass(slots=True)
class Tldr:
    """首屏三要素 —— 痛点 / 怎么解决 / 我能用吗。

    任一字段允许为空：模板会整行隐藏，而不是渲染出一个空壳。
    """

    pain: str = ""
    solution: str = ""
    fit: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"pain": self.pain, "solution": self.solution, "fit": self.fit}

    @property
    def is_empty(self) -> bool:
        return not (self.pain or self.solution or self.fit)


@dataclass(slots=True)
class Analysis:
    """LLM 结构化输出。"""

    one_liner: str = ""
    highlights: list[str] = field(default_factory=list)
    target_audience: str = ""
    difficulty: Difficulty = "medium"
    rating: int = 3
    rating_reason: str = ""
    detailed_intro: str = ""
    scores: Scores = field(default_factory=Scores)
    tldr: Tldr = field(default_factory=Tldr)
    # 项目类型标签。与 obsolete 否决位独立：demo_stunt 不被否决，
    # 它在 career_value 上自然拿低分；标签的价值是让读者一眼知道
    # 「这是能用的东西还是值得围观的东西」。
    project_type: ProjectType = "tool"
    # 业务分类键（categories.CATEGORY_LABELS）。回答「它干什么的业务」，
    # 报告索引页按它归组；与 project_type（形态）正交。
    category: str = "other"
    # 老掉牙一票否决。默认 False —— 字段缺失、解析失败、走降级，
    # 都不构成「判死」的依据，绝不能替没做过的判断下结论。
    obsolete: bool = False
    obsolete_reason: str = ""
    degraded: bool = False
    degrade_reason: str = ""
    raw_json: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "one_liner": self.one_liner,
            "tldr": self.tldr.as_dict(),
            "highlights": self.highlights,
            "target_audience": self.target_audience,
            "difficulty": self.difficulty,
            "rating": self.rating,
            "rating_reason": self.rating_reason,
            "detailed_intro": self.detailed_intro,
            "scores": self.scores.as_dict(),
            "project_type": self.project_type,
            "category": self.category,
            "obsolete": self.obsolete,
            "obsolete_reason": self.obsolete_reason,
        }


@dataclass(slots=True)
class AnalyzedProject:
    """一个候选项目的完整分析结果 — 报告生成与推送的唯一输入。"""

    repo: Repo
    analysis: Analysis
    analyzed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    report_path: str = ""
    report_url: str = ""
    status: Status = "skipped"
    error_message: str = ""
    # 取自候补池（往期分析过但没推送过），而非当天新抓取的
    from_backlog: bool = False
    backlog_analyzed_at: str = ""
    # 给出这份分析的模型。换模型后回头对比打分质量时全靠它
    llm_model: str = ""

    @property
    def validation_bonus(self) -> float:
        """外部验证加分：HN 入选 +5，人类精选 +5。

        这是「有人真拿它说事」的奖励，与「被 GitHub 围观」刻意区分 ——
        star 已折算进成熟度，围观不重复计分。上限 10 由两个来源
        天然封顶，min 只是给未来新增来源留的保险。
        """
        sig = self.repo.external_signals
        bonus = 0.0
        if sig.get("hn_points"):
            bonus += 5.0
        if sig.get("curated_by"):
            bonus += 5.0
        return min(bonus, 10.0)

    @property
    def total_score(self) -> float:
        return round(self.analysis.scores.total + self.validation_bonus, 1)

    def to_db_row(self) -> dict[str, Any]:
        return {
            "repo_name": self.repo.full_name,
            "repo_url": self.repo.html_url,
            "description": self.repo.description,
            "language": self.repo.language,
            "topics": json.dumps(self.repo.topics, ensure_ascii=False),
            "stars": self.repo.stars,
            "forks": self.repo.forks,
            "open_issues": self.repo.open_issues,
            "repo_created_at": self.repo.created_at,
            "repo_pushed_at": self.repo.pushed_at,
            "ai_summary": self.analysis.raw_json or json.dumps(
                self.analysis.as_dict(), ensure_ascii=False
            ),
            "one_liner": self.analysis.one_liner,
            "difficulty": self.analysis.difficulty,
            "rating": self.analysis.rating,
            "total_score": self.total_score,
            "report_path": self.report_path,
            "report_url": self.report_url,
            "from_backlog": int(self.from_backlog),
            "llm_model": self.llm_model,
            "source": self.repo.source,
            "project_type": self.analysis.project_type,
            "category": self.analysis.category,
            "external_signals": json.dumps(
                self.repo.external_signals, ensure_ascii=False
            ),
            "status": self.status,
            "error_message": self.error_message,
        }
