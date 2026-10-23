"""成熟度评分 — 由 GitHub 客观数据按确定性公式计算，不经过 LLM。

为什么不用 LLM 打这一维：LLM 只能从 README 猜「这项目成熟吗」，
而 demo 项目的 README 恰恰写得最漂亮。release、贡献者、提交时间、
fork/star 比这些字段 GitHub API 免费可得，是「有没有人真的在用、
真的在维护」的硬证据 —— 让分数建立在这上面，热度型 stunt 就
伪造不出来。

新生项目的天然保护：3 天大的项目贡献者必然少、release 必然没有。
公式对「项目太年轻，还没来得及证明自己」的情况取中性分而不是低分
—— 新生通道的候选主要靠 career_value + awareness（合计 55%）竞争，
不会被这一维压死。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from models import Repo

LOGGER = logging.getLogger(__name__)

# 四个子信号的权重
W_MAINTENANCE = 0.35
W_COLLABORATION = 0.25
W_RELEASE = 0.20
W_USAGE = 0.20

NEUTRAL = 50


@dataclass(frozen=True, slots=True)
class RepoSignals:
    """每个候选额外花 2 次 GitHub API 请求拿到的客观信号。

    任一字段可为 None（请求失败 / 仓库没有 release）——
    公式对 None 取中性分，不惩罚网络抖动。
    """

    contributors: int | None = None
    latest_release_at: str | None = None


def _days_since(iso: str | None, now: datetime) -> int | None:
    if not iso:
        return None
    try:
        ts = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0, (now - ts).days)


def _maintenance_score(repo: Repo, now: datetime) -> int:
    """提交新鲜度。这是四个子信号里唯一新生项目必然拿满分的。"""
    days = _days_since(repo.pushed_at, now)
    if days is None:
        return NEUTRAL
    if days <= 7:
        return 100
    if days <= 30:
        return 80
    if days <= 90:
        return 55
    if days <= 180:
        return 30
    return 10


def _collaboration_score(signals: RepoSignals) -> int:
    """贡献者数 —— 单人项目再热也只是一个人的作品。"""
    n = signals.contributors
    if n is None:
        return NEUTRAL
    if n <= 1:
        return 25
    if n <= 5:
        return 50
    if n <= 20:
        return 75
    return 95


def _release_score(repo: Repo, signals: RepoSignals, now: datetime) -> int:
    """release 有无与新旧。对太年轻的项目宽容 —— 没来得及发版不是罪。"""
    age_days = _days_since(repo.created_at, now)
    young = age_days is not None and age_days <= 90

    rel_days = _days_since(signals.latest_release_at, now)
    if rel_days is None:
        # 没查到 release：可能真没有，也可能是请求失败 —— 都无法区分，
        # 年轻项目取中性偏上，老项目取低分（一年了还没发过版）。
        return 60 if young else 25
    if rel_days <= 180:
        return 90
    return 50


def _usage_score(repo: Repo) -> int:
    """fork/star 比 —— 围观的人多 star 就多，真拿去改的人多 fork 才多。

    star 数很小的项目这个比值没有统计意义，取中性分。
    """
    if repo.stars < 50:
        return NEUTRAL
    ratio = repo.forks / repo.stars
    if ratio < 0.01:
        return 30
    if ratio < 0.03:
        return 50
    if ratio < 0.10:
        return 70
    return 85


def compute_maturity(repo: Repo, signals: RepoSignals | None = None,
                     now: datetime | None = None) -> int:
    """加权合成成熟度。任何子信号缺失都取中性分，不让网络抖动毁掉评分。"""
    now = now or datetime.now(timezone.utc)
    signals = signals or RepoSignals()

    parts = {
        "maintenance": _maintenance_score(repo, now),
        "collaboration": _collaboration_score(signals),
        "release": _release_score(repo, signals, now),
        "usage": _usage_score(repo),
    }
    total = (
        parts["maintenance"] * W_MAINTENANCE
        + parts["collaboration"] * W_COLLABORATION
        + parts["release"] * W_RELEASE
        + parts["usage"] * W_USAGE
    )
    score = int(round(total))
    LOGGER.debug(
        "成熟度 %s = %d (维护 %d / 协作 %d / 发布 %d / 使用 %d)",
        repo.full_name, score,
        parts["maintenance"], parts["collaboration"],
        parts["release"], parts["usage"],
    )
    return score


def signals_summary(repo: Repo, signals: RepoSignals | None) -> dict[str, Any]:
    """给 prompt 与报告用的客观事实摘要（人类可读）。"""
    signals = signals or RepoSignals()
    return {
        "contributors": signals.contributors,
        "latest_release_at": signals.latest_release_at,
        "pushed_at": repo.pushed_at,
        "fork_star_ratio": round(repo.forks / repo.stars, 4) if repo.stars else None,
        "open_issues": repo.open_issues,
    }
