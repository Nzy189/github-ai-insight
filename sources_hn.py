"""「社区验证」通道 — Hacker News Algolia API。

HN 上被从业者认真讨论过的 GitHub 项目，和 GitHub 上被围观的项目，
是两个分布。points + 评论数是「有人真拿它说事」的证据 —— 工程师
不会给一个装不起来的东西写三百条评论。

API 免费无鉴权：https://hn.algolia.com/api/v1/search_by_date
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

LOGGER = logging.getLogger(__name__)

HN_API = "https://hn.algolia.com/api/v1/search_by_date"

# github.com/{owner}/{repo}，容忍大小写、连字符、下划线、点。
# 排除 github.com 自身的非仓库路径（orgs/topics/features/blog 等）。
# 前面不能紧挨字母/点/连字符：hellogithub.com/repository/xxx、
# api.github.com/repos/x 都不是仓库链接（实测 HelloGitHub README 里就有）
_REPO_RE = re.compile(
    r"(?<![\w.\-])(?:www\.)?github\.com/([A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+)(?:/([^/?#\s)]+))?",
    re.IGNORECASE,
)
_NON_REPO_PREFIXES = (
    "orgs/", "topics/", "features/", "blog/", "about/", "pricing/",
    "site/", "marketplace/", "sponsors/", "settings/",
)
# 这些「仓库」其实是 GitHub 官方账号下的页面，不是项目
_OFFICIAL_OWNERS = {"github", "github-events", "githubnext"}

# 实测近 7 天约 1/6 的命中是 golang/go 的 issue、php-src 的发版、mitmproxy
# 的某次提交 —— 这些不是「从业者推荐了这个项目」，算进验证加分是噪音
_EVENT_SEGMENTS = {
    "issues", "pull", "pulls", "commit", "commits", "releases",
    "compare", "discussions", "actions", "security",
}

_TIMEOUT = 20


class HNError(RuntimeError):
    """HN 抓取失败。"""


@dataclass(frozen=True, slots=True)
class HNStory:
    """一条命中 GitHub 仓库的 HN 讨论帖。"""

    repo_full_name: str
    points: int
    comments: int
    title: str
    url: str
    object_id: str


def _clean_full_name(raw: str) -> str | None:
    """把正则抠出的 owner/repo 规整成标准形：去尾斜杠、去 .git 后缀。

    刻意不用 rstrip(".git") —— rstrip 是字符集不是后缀，
    会把 fastapi 剥成 fastap、把 bert 剥成 ber。
    """
    full_name = raw.lower()
    if full_name.endswith("/"):
        full_name = full_name[:-1]
    if full_name.endswith(".git"):
        full_name = full_name[:-4]
    owner, _, name = full_name.partition("/")
    if not owner or not name:
        return None
    if owner in _OFFICIAL_OWNERS:
        return None
    # github.com 自身的非仓库路径（orgs/ topics/ features/ …）
    if full_name.startswith(_NON_REPO_PREFIXES):
        return None
    return full_name


def extract_repo_from_url(url: str) -> str | None:
    """从 HN 帖子的链接里抠出 owner/repo。抠不出返回 None。"""
    if not url:
        return None
    match = _REPO_RE.search(url)
    if not match:
        return None
    if (match.group(2) or "").lower() in _EVENT_SEGMENTS:
        return None
    return _clean_full_name(match.group(1))


def fetch_hn_repos(
    *,
    days: int = 7,
    min_points: int = 10,
    limit: int = 30,
    session: requests.Session | None = None,
    now: datetime | None = None,
) -> list[HNStory]:
    """抓近 N 天、达到分数门槛、链接指向 GitHub 仓库的 HN 帖子。

    同一仓库被多条帖子命中时取分数最高的一条。
    """
    now = now or datetime.now(timezone.utc)
    since_ts = int((now - timedelta(days=days)).timestamp())
    params = {
        "query": "github.com",
        "tags": "story",
        "numericFilters": f"points>={min_points},created_at_i>{since_ts}",
        "hitsPerPage": 100,  # 实测 7 天约 70 条，50 会截断
    }

    session = session or requests.Session()
    try:
        resp = session.get(HN_API, params=params, timeout=_TIMEOUT)
        resp.raise_for_status()
        payload: dict[str, Any] = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise HNError(f"HN API 请求失败: {exc}") from exc

    hits = payload.get("hits") or []
    LOGGER.info("HN 命中 %d 条帖子（近 %d 天 ≥%d 分）", len(hits), days, min_points)

    best: dict[str, HNStory] = {}
    for hit in hits:
        url = hit.get("url") or ""
        full_name = extract_repo_from_url(url)
        if not full_name:
            continue
        story = HNStory(
            repo_full_name=full_name,
            points=int(hit.get("points") or 0),
            comments=int(hit.get("num_comments") or 0),
            title=str(hit.get("title") or ""),
            url=url,
            object_id=str(hit.get("objectID") or ""),
        )
        existing = best.get(full_name)
        if existing is None or story.points > existing.points:
            best[full_name] = story

    ranked = sorted(best.values(), key=lambda s: s.points, reverse=True)[:limit]
    LOGGER.info("HN 去重后 %d 个仓库，取前 %d 个", len(best), len(ranked))
    return ranked
