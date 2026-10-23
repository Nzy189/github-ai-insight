"""「人类精选」通道 — 解析人类编辑维护的 GitHub 推荐存档。

这是 X 信号的免费等价物：GitHubDaily 是 X 上最知名的 GitHub 项目
推荐账号之一，它的全部推荐都归档在 GitHub 仓库里；HelloGitHub 月刊
与阮一峰周刊同理。人类编辑「选了它」本身就是一层质量过滤 ——
比 star 数硬得多。

通用解析策略（不依赖各仓库的具体文件布局）：
  1. 查源仓库近 N 天的提交列表
  2. 取最近几条提交的变更文件名（只留 markdown）
  3. 拉这些文件的当前全文，提取 github.com/{owner}/{repo} 链接
  4. DB 去重滤掉早已见过的项目 —— 文件里历史推荐多没关系，
     见过的自然被滤掉，新推荐正是我们要的
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

import requests

from github_client import API_ROOT, GitHubClient, GitHubError

LOGGER = logging.getLogger(__name__)

RAW_ROOT = "https://raw.githubusercontent.com"

# 前面不能紧挨字母/点/连字符：hellogithub.com/repository/xxx、
# api.github.com/repos/x 都不是仓库链接（实测 HelloGitHub README 里就有）
_REPO_RE = re.compile(
    r"(?<![\w.\-])(?:www\.)?github\.com/([A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+)(?:/([^/?#\s)]+))?",
    re.IGNORECASE,
)
_OFFICIAL_OWNERS = {"github", "github-events", "githubnext"}
_NON_REPO_PREFIXES = (
    "orgs/", "topics/", "features/", "blog/", "about/", "pricing/",
    "site/", "marketplace/", "sponsors/", "settings/",
)

_TIMEOUT = 20
_MAX_COMMIT_DETAILS = 3   # 每个源最多看几条提交的变更文件
_MAX_FILES_PER_SOURCE = 5 # 每个源最多拉几个 md 文件全文
_PER_SOURCE_LIMIT = 40    # 每个源最多产出多少个候选仓库


class CuratedError(RuntimeError):
    """单个精选源的解析失败（只影响该源，不影响其他源）。"""


@dataclass(frozen=True, slots=True)
class CuratedSource:
    name: str
    repo: str


@dataclass(frozen=True, slots=True)
class CuratedPick:
    repo_full_name: str
    curated_by: str


# 默认源。用户可通过 CURATED_SOURCES 覆盖（格式: name:owner/repo, 逗号分隔）。
DEFAULT_SOURCES = (
    CuratedSource(name="GitHubDaily", repo="GitHubDaily/GitHubDaily"),
    CuratedSource(name="HelloGitHub", repo="521xueweihan/HelloGitHub"),
    CuratedSource(name="ruanyf-weekly", repo="ruanyf/weekly"),
)


def extract_repo_links(text: str, *, exclude: str = "") -> set[str]:
    """从 markdown 全文里抠出仓库全名。exclude 用于排除源仓库自身。"""
    return set(_ordered_repo_links(text, exclude=exclude))


def _ordered_repo_links(text: str, *, exclude: str = "") -> list[str]:
    """同上，但按在文中首次出现的顺序返回 —— 截断时保留的是期刊靠前的推荐，
    而不是按字母序随机丢一半。"""
    found: dict[str, None] = {}
    for match in _REPO_RE.finditer(text or ""):
        raw = match.group(1).lower()
        # 与 sources_hn 同理：rstrip(".git") 是字符集会误伤 fastapi，
        # 按后缀精确处理
        if raw.endswith("/"):
            raw = raw[:-1]
        if raw.endswith(".git"):
            raw = raw[:-4]
        owner, _, name = raw.partition("/")
        if not owner or not name or owner in _OFFICIAL_OWNERS:
            continue
        if raw.startswith(_NON_REPO_PREFIXES):
            continue
        if exclude and raw == exclude.lower():
            continue
        found[raw] = None
    return list(found)


def _recent_markdown_files(
    client: GitHubClient, source: CuratedSource, since_iso: str
) -> list[str]:
    """源仓库近 N 天有提交 → 最近几条提交动过的 markdown 文件名。"""
    resp = client.get_json(
        f"{API_ROOT}/repos/{source.repo}/commits",
        params={"since": since_iso, "per_page": 10},
    )
    commits = resp or []
    if not commits:
        LOGGER.info("源 %s 近期无提交，跳过", source.name)
        return []

    # 实测 HelloGitHub 发新一期的那次提交同时改了 24 个旧期刊文件（修链接），
    # 按文件名取前几个会拿到旧期、漏掉新期。新期刊 = 新增文件，有新增就只看新增；
    # 都是修改（如某次纯修订）才退回看修改过的文件。
    added: list[str] = []
    modified: list[str] = []
    for commit in commits[:_MAX_COMMIT_DETAILS]:
        sha = commit.get("sha") or ""
        if not sha:
            continue
        try:
            detail = client.get_json(f"{API_ROOT}/repos/{source.repo}/commits/{sha}")
        except GitHubError as exc:
            LOGGER.warning("源 %s 提交详情获取失败 %s: %s", source.name, sha[:8], exc)
            continue
        for f in (detail or {}).get("files") or []:
            filename = str(f.get("filename") or "")
            if not filename.lower().endswith((".md", ".markdown")):
                continue
            bucket = added if f.get("status") == "added" else modified
            if filename not in added and filename not in modified:
                bucket.append(filename)
    return (added or modified)[:_MAX_FILES_PER_SOURCE]


def _fetch_raw(source: CuratedSource, path: str) -> str:
    url = f"{RAW_ROOT}/{source.repo}/HEAD/{path}"
    resp = requests.get(url, timeout=_TIMEOUT)
    if not resp.ok:
        raise CuratedError(f"raw 文件拉取失败 {resp.status_code}: {url[:100]}")
    return resp.text or ""


def fetch_curated_repos(
    client: GitHubClient,
    *,
    sources: tuple[CuratedSource, ...] = DEFAULT_SOURCES,
    since_iso: str,
) -> list[CuratedPick]:
    """从全部精选源收集近期推荐的仓库。单源失败跳过，互不影响。"""
    picks: dict[str, set[str]] = {}

    for source in sources:
        try:
            files = _recent_markdown_files(client, source, since_iso)
            if not files:
                continue
            links: dict[str, None] = {}
            for path in files:
                for name in _ordered_repo_links(_fetch_raw(source, path),
                                                exclude=source.repo):
                    links[name] = None
            if not links:
                LOGGER.info("源 %s 的 %d 个文件里没有仓库链接", source.name, len(files))
                continue
            ranked = list(links)[:_PER_SOURCE_LIMIT]
            LOGGER.info("源 %s 提取到 %d 个仓库链接", source.name, len(ranked))
            for full_name in ranked:
                # 多源同时推荐 = 更强的信号，来源全部记下
                picks.setdefault(full_name, set()).add(source.name)
        except (GitHubError, CuratedError, requests.RequestException) as exc:
            LOGGER.warning("精选源 %s 解析失败，跳过: %s", source.name, exc)

    result = [
        CuratedPick(full_name, ",".join(sorted(names)))
        for full_name, names in picks.items()
    ]
    LOGGER.info("人类精选通道共 %d 个候选仓库", len(result))
    return result
