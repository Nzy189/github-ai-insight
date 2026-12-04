"""GitHub AI Insight — 主入口：流程编排 + APScheduler 调度 + CLI。

用法见 README.md / LOCAL_TESTING.md，或 `python main.py --help`。
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import webbrowser
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from pydantic import ValidationError

from ai_analyzer import AIAnalyzer, LLMClient, pick_winner, restore_from_backlog
from config import Settings, apply_tls_settings, load_settings, setup_logging
from db import Database
from github_client import GitHubClient, GitHubError, SearchChannel
from model_quota import ExhaustedModelStore
from models import AnalyzedProject
from report_generator import ReportGenerator
from wechat_notifier import WeChatNotifier

LOGGER = logging.getLogger("main")


# ====================================================================== 结果


@dataclass(slots=True)
class RunSummary:
    """一次执行的结果，便于测试断言与日志汇总。"""

    ok: bool = False
    reason: str = ""
    fetched: int = 0
    candidates: int = 0
    analyzed: int = 0
    top_score: float | None = None
    winner: AnalyzedProject | None = None
    report_path: str = ""
    archive_path: str = ""
    report_url: str = ""
    pushed: bool = False
    degraded: bool = False
    from_backlog: bool = False
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "fetched": self.fetched,
            "candidates": self.candidates,
            "winner": self.winner.repo.full_name if self.winner else None,
            "total_score": self.winner.total_score if self.winner else None,
            "report_path": self.report_path,
            "archive_path": self.archive_path,
            "report_url": self.report_url,
            "pushed": self.pushed,
            "degraded": self.degraded,
            "from_backlog": self.from_backlog,
            "errors": self.errors,
        }


def classify_loser(project: AnalyzedProject, reject_below: float) -> str:
    """落选项目该进候补池、被淘汰，还是等着重试。

    降级分析不适用淘汰规则：那 50 分是分析失败时的占位值，不代表项目差，
    因一次网络抖动就把项目永久拉黑是错的。
    """
    # 老掉牙是一票否决，与分数无关 —— 单独存一个状态，
    # 事后才能审计「因为过时被毙」的有没有误杀，而不是和低分项混成一堆。
    if project.analysis.obsolete:
        return "obsolete"
    if project.analysis.degraded:
        return "retry"
    if project.total_score < reject_below:
        return "rejected"
    return "skipped"


def _backlog_repo_still_alive(github: Any, project: AnalyzedProject) -> bool:
    """推候补项目前确认仓库还在。客户端不支持检查时一律放行。"""
    check = getattr(github, "repo_exists", None)
    if check is None:
        return True
    try:
        return bool(check(project.repo.full_name))
    except Exception:  # noqa: BLE001 — 检查本身出错不该拦住推送
        LOGGER.warning("仓库存活检查异常，按存活处理: %s", project.repo.full_name)
        return True


# ====================================================================== 组装


def build_components(settings: Settings) -> dict[str, Any]:
    """按配置装配各组件。mock 模式下换成假客户端，其余逻辑完全一致。"""
    settings.ensure_dirs()

    if settings.mock_mode:
        from mock_data import (
            MockGitHubClient,
            MockLLMClient,
            MockWeChatSession,
            mock_fetch_curated_repos,
            mock_fetch_hn_repos,
        )

        github: Any = MockGitHubClient()
        llm: Any = MockLLMClient()
        notifier = WeChatNotifier(
            settings.wechat_webhook_url or "mock://webhook",
            session=MockWeChatSession(),  # type: ignore[arg-type]
            retry_delays=(),
        )
        model_name = "mock-model"
        hn_fetch: Any = mock_fetch_hn_repos
        curated_fetch: Any = mock_fetch_curated_repos
    else:
        github = GitHubClient(settings.github_token)
        llm = (
            LLMClient(
                api_key=settings.llm_api_key,
                base_url=settings.llm_base_url,
                model=settings.llm_models,
                exhausted_store=ExhaustedModelStore(settings.exhausted_models_path),
                provider=settings.llm_provider,
                timeout=settings.llm_timeout,
                max_tokens=settings.llm_max_tokens,
                session=requests.Session(),
            )
            if settings.llm_api_key
            else None
        )
        notifier = WeChatNotifier(settings.wechat_webhook_url)
        model_name = ", ".join(settings.llm_models)
        from sources_curated import fetch_curated_repos
        from sources_hn import fetch_hn_repos

        hn_fetch = fetch_hn_repos
        curated_fetch = fetch_curated_repos

    return {
        "db": Database(settings.db_path),
        "github": github,
        "analyzer": AIAnalyzer(llm),
        "generator": ReportGenerator(
            settings.reports_dir,
            settings.archive_dir,
            report_base_url=settings.report_base_url,
            model_name=model_name,
        ),
        "notifier": notifier,
        "hn_fetch": hn_fetch,
        "curated_fetch": curated_fetch,
    }


# ====================================================================== 流程


def build_search_channels(settings: Settings) -> list[SearchChannel]:
    """两条互补的 GitHub 搜索通道 —— 少任何一条，都有一整类项目永远看不见。

    新生：近几天创建、门槛低 —— 系统的本职，发现刚出生的项目。
    新星：近几个月创建、门槛高 —— 补上「早就建好、最近才火」这一类。
    """
    channels = [
        SearchChannel("新生", days=settings.search_days,
                      min_stars=settings.min_stars, source_key="newborn")
    ]
    if settings.rising_enabled:
        channels.append(
            SearchChannel("新星", days=settings.rising_days,
                          min_stars=settings.rising_min_stars, source_key="rising")
        )
    return channels


# 发现来源的展示优先级：外部验证（hn/curated）比 GitHub 搜索更有信息量，
# 同一仓库多通道命中时报告页展示优先级高的那个
_SOURCE_PRIORITY = {"hn": 3, "curated": 2, "rising": 1, "newborn": 0}


def _fetch_hn_channel(
    settings: Settings, github: Any, limit: int, hn_fetch: Any
) -> tuple[list, list[str]]:
    """社区验证通道：HN 讨论 → 仓库元数据。返回 (repos, errors)。"""
    if not settings.hn_enabled or hn_fetch is None:
        return [], []
    try:
        stories = hn_fetch(
            days=settings.hn_days, min_points=settings.hn_min_points, limit=limit
        )
    except Exception as exc:  # noqa: BLE001 — 通道级兜底，任何异常都不毁整轮
        from sources_hn import HNError

        if not isinstance(exc, HNError):
            LOGGER.error("HN 通道意外异常，跳过: %s", exc)
        else:
            LOGGER.error("HN 通道抓取失败，跳过: %s", exc)
        return [], [f"HN 通道: {exc}"]

    story_by_repo = {s.repo_full_name: s for s in stories}
    fetch_meta = getattr(github, "fetch_repo_metadata", None)
    repos = fetch_meta(list(story_by_repo)) if fetch_meta else []
    for repo in repos:
        story = story_by_repo.get(repo.full_name)
        repo.source = "hn"
        if story:
            repo.external_signals = {
                "hn_points": story.points,
                "hn_comments": story.comments,
                "hn_title": story.title,
            }
    LOGGER.info("HN 通道得到 %d 个仓库", len(repos))
    return repos, []


def _fetch_curated_channel(
    settings: Settings, github: Any, limit: int, curated_fetch: Any
) -> tuple[list, list[str]]:
    """人类精选通道：推荐存档 → 仓库元数据。返回 (repos, errors)。

    单源失败在 fetcher 内部已消化，这里不再产生 error ——
    三个源全挂才算这条通道挂，而那种情况它返回空列表，
    与「近期没有新推荐」无法区分，静默跳过即可。
    """
    if not settings.curated_enabled or curated_fetch is None:
        return [], []
    since = datetime.now().astimezone() - timedelta(days=settings.curated_days)
    picks = curated_fetch(
        github, since_iso=since.strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    pick_by_repo = {p.repo_full_name: p for p in picks}
    fetch_meta = getattr(github, "fetch_repo_metadata", None)
    repos = fetch_meta(list(pick_by_repo)[:limit]) if fetch_meta else []
    for repo in repos:
        repo.source = "curated"
        pick = pick_by_repo.get(repo.full_name)
        if pick:
            repo.external_signals = {"curated_by": pick.curated_by}
    LOGGER.info("人类精选通道得到 %d 个仓库", len(repos))
    return repos, []


def _merge_channels(per_channel: list[list], limit: int) -> list:
    """四通道交替取样 + 跨通道信号合并。

    同一仓库被多条通道命中是更强的验证信号：external_signals 取并集，
    source 取优先级高的（hn > curated > rising > newborn）。
    """
    from github_client import _interleave

    signals: dict[str, dict] = {}
    best_source: dict[str, str] = {}
    for channel_repos in per_channel:
        for repo in channel_repos:
            if repo.external_signals:
                signals.setdefault(repo.full_name, {}).update(repo.external_signals)
            cur = best_source.get(repo.full_name)
            if cur is None or _SOURCE_PRIORITY.get(repo.source, 0) > _SOURCE_PRIORITY.get(cur, 0):
                best_source[repo.full_name] = repo.source

    pooled = _interleave(per_channel, limit)
    for repo in pooled:
        merged_sig = signals.get(repo.full_name)
        if merged_sig:
            # 先并上其他通道的信号，再保留本通道已有的键（本通道是 firsthand 数据）
            repo.external_signals = {**merged_sig, **repo.external_signals}
        repo.source = best_source.get(repo.full_name, repo.source)
    return pooled


def run_once(settings: Settings, *, report_date: date | None = None,
             components: dict[str, Any] | None = None) -> RunSummary:
    """执行一次完整流程：抓取 → 去重 → 分析 → 选优 → 报告 → 推送 → 归档。

    开始时往 runs 表落一笔、结束后补全（dry-run 除外）。报告首页的「运行概况」靠它区分
    「正在跑」「当天没推送」「当天服务没跑」「跑到一半被打断」。
    """
    report_date = report_date or datetime.now(ZoneInfo(settings.timezone)).date()
    comps = components or build_components(settings)
    db: Database = comps["db"]
    summary = RunSummary()
    run_id = _start_run(settings, db, report_date)
    try:
        _run_pipeline(settings, report_date, comps, summary)
    except Exception as exc:
        summary.ok = False
        summary.reason = f"执行异常: {exc}"
        _finish_run(settings, db, run_id, summary)
        raise
    _finish_run(settings, db, run_id, summary)
    return summary


def _start_run(settings: Settings, db: Database, report_date: date) -> int | None:
    if settings.dry_run:
        return None
    try:
        return db.start_run(report_date.isoformat(),
                            datetime.now(timezone.utc).isoformat(timespec="seconds"))
    except Exception as exc:  # noqa: BLE001 —— 记账失败不能影响主流程
        LOGGER.warning("运行记录写入失败: %s", exc)
        return None


def _finish_run(settings: Settings, db: Database, run_id: int | None,
                summary: RunSummary) -> None:
    if settings.dry_run or run_id is None:
        return
    try:
        db.finish_run(run_id, {
            "ok": int(summary.ok),
            "fetched": summary.fetched,
            "candidates": summary.candidates,
            "analyzed": summary.analyzed,
            # notify_empty 时 pushed 也会是 True（推的是「今日无推荐」），只有有赢家才算推送了项目
            "pushed_count": 1 if summary.pushed and summary.winner is not None else 0,
            "top_score": summary.top_score,
            "reason": summary.reason,
            "error": "; ".join(summary.errors)[:500],
        })
    except Exception as exc:  # noqa: BLE001 —— 记账失败不能影响主流程
        LOGGER.warning("运行记录写入失败: %s", exc)


def _run_pipeline(settings: Settings, report_date: date, comps: dict[str, Any],
                  summary: RunSummary) -> RunSummary:
    db: Database = comps["db"]
    github = comps["github"]
    analyzer: AIAnalyzer = comps["analyzer"]
    generator: ReportGenerator = comps["generator"]
    notifier: WeChatNotifier = comps["notifier"]

    LOGGER.info("=" * 64)
    LOGGER.info("开始执行 | 日期 %s | 时区 %s", report_date, settings.timezone)

    # --- 1. 抓取（四通道）-----------------------------------------------
    # 捞一个比候选数大得多的池子：去重必须发生在截断【之前】。
    # 否则前 N 名一旦全被推过，候选就是 0，而排在后面那些从没看过的
    # 项目会被白白丢掉 —— 系统看起来还在跑，实际已经停止发现新项目了。
    pool_limit = settings.candidate_count * settings.candidate_pool_factor
    per_channel: list[list] = []
    channel_errors: list[str] = []

    try:
        per_channel.append(
            github.search_channels(
                channels=build_search_channels(settings), limit=pool_limit
            )
        )
    except GitHubError as exc:
        LOGGER.error("GitHub 搜索通道全部失败: %s", exc)
        channel_errors.append(f"GitHub 搜索: {exc}")

    hn_repos, hn_errors = _fetch_hn_channel(
        settings, github, pool_limit, comps.get("hn_fetch")
    )
    per_channel.append(hn_repos)
    channel_errors.extend(hn_errors)

    curated_repos, _ = _fetch_curated_channel(
        settings, github, pool_limit, comps.get("curated_fetch")
    )
    per_channel.append(curated_repos)

    repos = _merge_channels(per_channel, pool_limit)

    # 部分通道失败可以容忍（其余通道照常供候选）；全部通道都颗粒无收
    # 且存在报错，必须当作「抓取故障」上报 —— 否则会被下游误判成
    # 「今日无新项目」而静默跳过。
    if not repos and channel_errors:
        summary.reason = f"全部抓取通道失败: {channel_errors[0]}"
        summary.errors.extend(channel_errors)
        LOGGER.error("全部抓取通道失败，本次跳过")
        return summary
    # 部分失败不阻断，但要记进 summary，否则某条通道长期挂掉没人知道
    summary.errors.extend(channel_errors)

    # 作者本人已归档 = 明确宣布不再维护，这是唯一无需模型判断的老掉牙硬信号。
    # 在去重之前就丢掉：它们不该占用候选名额，更不该花 LLM 的钱去问。
    archived = [r for r in repos if r.archived]
    if archived:
        LOGGER.info("丢弃 %d 个已归档仓库: %s", len(archived),
                    ", ".join(r.full_name for r in archived[:5]))
        repos = [r for r in repos if not r.archived]

    summary.fetched = len(repos)
    LOGGER.info("抓取到 %d 个仓库", len(repos))

    # --- 2. 去重 -------------------------------------------------------
    new_names = db.filter_new([r.full_name for r in repos])
    fresh = [r for r in repos if r.full_name in new_names]
    # 去重之后才截断到候选数：排名靠后的项目在前面的被推完后能自然递补
    candidates = fresh[: settings.candidate_count]
    summary.candidates = len(candidates)
    LOGGER.info(
        "去重后剩余 %d 个未推送，取前 %d 个分析", len(fresh), len(candidates)
    )

    # --- 3. 分析打分 ---------------------------------------------------
    projects: list[AnalyzedProject] = []
    if candidates:
        github.enrich(candidates, max_chars=settings.readme_max_chars)
        # 每个候选花 2 次请求拉客观信号（贡献者 / 最新 release），
        # 只对进入最终候选名单的项目花这个钱。mock 客户端没有这个
        # 方法时跳过 —— maturity 公式对缺失信号取中性分。
        fetch_signals = getattr(github, "fetch_repo_signals", None)
        if fetch_signals is not None:
            signals_by_repo = {}
            for repo in candidates:
                try:
                    signals_by_repo[repo.full_name] = fetch_signals(repo.full_name)
                except Exception:  # noqa: BLE001 — 单个仓库的信号失败不该毁掉整轮
                    LOGGER.warning("客观信号获取异常 %s，按缺失处理", repo.full_name)
                    signals_by_repo[repo.full_name] = None
            projects = analyzer.analyze_all(
                candidates, signals_by_repo=signals_by_repo
            )
        else:
            projects = analyzer.analyze_all(candidates)
        for p in sorted(projects, key=lambda x: x.total_score, reverse=True):
            LOGGER.info(
                "  %-40s 总分 %5.1f %s",
                p.repo.full_name, p.total_score, "(降级)" if p.analysis.degraded else "",
            )
    else:
        LOGGER.info("今日无新项目 —— 直接看候补池")
    summary.analyzed = len(projects)
    scored = [p.total_score for p in projects
              if not p.analysis.degraded and not p.analysis.obsolete]
    summary.top_score = max(scored) if scored else None

    # --- 4. 选优：今天的候选 ∪ 候补池，取全局最高分 ----------------------
    # 每天分析 5 个只推 1 个，落选的 4 个过了 GitHub「近 3 天」的搜索窗口
    # 就再也不会出现在候选里。它们的完整分析结果还在库里，当天所有新项目
    # 都打不过其中某一个时，就把那个顶上来推 —— 无需再调 LLM。
    # 老掉牙的项目不参与评选。刻意不改 pick_winner —— 它是个纯粹的取最大值，
    # 把否决逻辑塞进去会让「为什么这个没赢」变得难以追查。
    contenders = [p for p in projects if not p.analysis.obsolete]
    if len(contenders) < len(projects):
        LOGGER.info("%d 个项目因老掉牙被否决，不参与评选", len(projects) - len(contenders))

    today_winner = pick_winner(contenders)
    winner = today_winner
    backlog_row = db.best_backlog()

    if backlog_row is not None:
        backlog_score = float(backlog_row.get("total_score") or 0)
        today_score = today_winner.total_score if today_winner else -1.0
        LOGGER.info(
            "候补池 %d 条，最高 %s (%.1f) vs 今日最高 %.1f",
            db.backlog_size(), backlog_row.get("repo_name"), backlog_score, today_score,
        )
        if backlog_score > today_score:
            restored = restore_from_backlog(backlog_row)
            if restored is not None and _backlog_repo_still_alive(github, restored):
                winner = restored
                summary.from_backlog = True
                LOGGER.info("改用候补池项目（当日新项目均未超过它）")

    if winner is None:
        # 可能是真的没抓到，也可能是分析过了但全被否决。后者必须落库，
        # 否则明天会把同一批项目重新抓回来、重新花 LLM 的钱、再否决一次。
        for p in projects:
            p.status = classify_loser(p, settings.reject_below)
            db.save_project(p.to_db_row())
        LOGGER.info("今日无可推送项目（分析 %d 个，候补池 %d 条）",
                    len(projects), db.backlog_size())
        summary.reason = "全部候选均被否决" if projects else "去重后无候选项目"
        summary.ok = True
        if settings.notify_empty and not settings.dry_run:
            result = notifier.push_empty(report_date)
            summary.pushed = result.ok
            if not result.ok and not result.skipped:
                summary.errors.append(result.message)
        return summary

    # 全场最高分都不及格 —— 宁可今天不推，也不推垃圾
    if winner.total_score < settings.reject_below and not winner.analysis.degraded:
        LOGGER.info(
            "最高分 %.1f 低于阈值 %.1f，本次不推送",
            winner.total_score, settings.reject_below,
        )
        summary.reason = f"最高分 {winner.total_score:.1f} 低于阈值 {settings.reject_below:.1f}"
        summary.ok = True
        for p in projects:
            p.status = classify_loser(p, settings.reject_below)
            db.save_project(p.to_db_row())
        return summary

    summary.winner = winner
    summary.degraded = winner.analysis.degraded
    LOGGER.info(
        "🏆 胜出: %s (%.1f 分)%s",
        winner.repo.full_name, winner.total_score,
        f" —— 往期精选，分析于 {winner.backlog_analyzed_at}" if winner.from_backlog else "",
    )

    # --- 5. 生成报告 + 归档 --------------------------------------------
    report_path, report_url = generator.write_report(winner, report_date)
    summary.report_path, summary.report_url = str(report_path), report_url

    # --- 6. 推送 -------------------------------------------------------
    if settings.dry_run:
        LOGGER.info("dry-run 模式，跳过企微推送")
        winner.status = "skipped"
    else:
        result = notifier.push_project(winner, report_date)
        summary.pushed = result.ok
        if result.ok:
            winner.status = "degraded" if winner.analysis.degraded else "pushed"
        elif result.skipped:
            winner.status = "skipped"  # 未配置 webhook：明天仍可重推
        else:
            winner.status = "failed"
            winner.error_message = result.message
            summary.errors.append(result.message)

    # --- 7. 归档 + 落库 ------------------------------------------------
    summary.archive_path = str(generator.write_archive(winner, report_date))

    db.save_project(winner.to_db_row(), mark_pushed=summary.pushed)
    tally: dict[str, int] = {}
    for loser in projects:
        if loser is winner:
            continue
        loser.status = classify_loser(loser, settings.reject_below)
        tally[loser.status] = tally.get(loser.status, 0) + 1
        db.save_project(loser.to_db_row())
        # 只给真正进候补池的落一份文本副本。SQLite 是候补池的唯一副本，
        # NAS 上那个库损坏就全没了；被淘汰和待重试的没有保存价值。
        if loser.status == "skipped":
            try:
                generator.write_archive(loser, report_date, subdir="backlog")
            except OSError as exc:
                LOGGER.warning("候补归档写入失败 %s: %s", loser.repo.full_name, exc)
    if tally:
        LOGGER.info(
            "落选去向: %s",
            " · ".join(f"{k} {v}" for k, v in sorted(tally.items())),
        )

    summary.ok = True
    summary.reason = "完成"
    LOGGER.info("执行完成 | 报告 %s | 推送 %s", report_path.name, "成功" if summary.pushed else "未发送")
    LOGGER.info("=" * 64)
    return summary


# ====================================================================== 调度


def next_fire_time(settings: Settings) -> datetime | None:
    """算出下一次执行时间。

    刻意从 trigger 直接算，而不是读 `scheduler.get_jobs()[0].next_run_time` ——
    在 `scheduler.start()` 之前任务处于 pending 状态，那个属性压根不存在，
    读它会抛 AttributeError 并让整个常驻进程崩掉（容器会无限重启）。
    """
    from apscheduler.triggers.cron import CronTrigger

    tz = ZoneInfo(settings.timezone)
    hour, minute = settings.execution_time.split(":")
    trigger = CronTrigger(hour=int(hour), minute=int(minute), timezone=tz)
    return trigger.get_next_fire_time(None, datetime.now(tz))


def run_scheduler(settings: Settings) -> None:
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger

    tz = ZoneInfo(settings.timezone)
    hour, minute = settings.execution_time.split(":")

    server = None
    if settings.serve_reports:
        import report_server

        server = report_server.start_background(settings.data_dir, settings.http_port,
                                                     timezone_name=settings.timezone,
                                                     schedule_time=settings.execution_time)

    _startup_llm_check(settings)

    trigger = CronTrigger(hour=int(hour), minute=int(minute), timezone=tz)

    scheduler = BlockingScheduler(timezone=tz)
    scheduler.add_job(
        lambda: _safe_run(settings),
        trigger,
        id="daily_insight",
        name="GitHub AI 日报",
        misfire_grace_time=3600,
        coalesce=True,
        max_instances=1,
    )

    LOGGER.info("调度已启动 | 每日 %s (%s)", settings.execution_time, settings.timezone)
    LOGGER.info("下次执行: %s", next_fire_time(settings))

    def _shutdown(signum, frame):  # noqa: ANN001, ARG001
        LOGGER.info("收到信号 %s，正在退出...", signum)
        scheduler.shutdown(wait=False)
        if server:
            server.shutdown()
        sys.exit(0)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, AttributeError):  # 非主线程 / 平台不支持
            pass

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        LOGGER.info("调度器已停止")
    finally:
        if server:
            server.shutdown()


def _startup_llm_check(settings: Settings) -> None:
    """常驻启动时验一次 LLM 配置，结果只写日志，绝不阻止启动。

    换模型或换 API 之后重启容器，配错了这里立刻报出来；否则要等到
    第二天执行时间收到一条全降级的日报才会发现。
    """
    if settings.mock_mode or not settings.startup_llm_check:
        return
    if not settings.llm_api_key:
        LOGGER.warning("启动自检：LLM_API_KEY 未配置，分析将全部降级")
        return

    from ai_analyzer import FatalLLMError, LLMError, extract_json

    LOGGER.info("启动自检：验证 LLM 配置 %s @ %s", ", ".join(settings.llm_models), settings.llm_base_url)
    client = LLMClient(
        api_key=settings.llm_api_key,
        base_url=settings.llm_base_url,
        model=settings.llm_models,
        exhausted_store=ExhaustedModelStore(settings.exhausted_models_path),
        provider=settings.llm_provider,
        timeout=min(settings.llm_timeout, 60),
        max_tokens=256,
        session=requests.Session(),
    )
    try:
        reply = client.complete(
            "你是一个测试助手，只输出 JSON。",
            '请原样返回：{"ok": true}',
        )
    except (FatalLLMError, LLMError) as exc:
        LOGGER.error("⚠️ 启动自检失败：%s —— 分析会全部降级，请检查 .env 后重启容器", exc)
        return

    try:
        extract_json(reply)
    except ValueError:
        LOGGER.warning("启动自检：模型可连通但未返回可解析 JSON，可能频繁降级；建议换模型")
        return
    LOGGER.info("启动自检通过 ✓（当前可用模型: %s）", client.model)


def _safe_run(settings: Settings) -> None:
    """调度回调包一层，任何异常都不能让调度器挂掉。"""
    try:
        run_once(settings)
    except Exception:  # noqa: BLE001
        LOGGER.exception("定时任务执行异常")


# ====================================================================== CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python main.py",
        description="GitHub AI Insight — 每日 AI 开源项目日报",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""示例:
  python main.py --now                    立即执行一次（真实 API）
  python main.py --now --mock --open      本地假数据跑通全链路并打开报告
  python main.py --now --dry-run          执行但不推送企微
  python main.py --now --candidates 10    临时调大候选数量
  python main.py --show-config            查看当前配置
  python main.py --test-llm               验证 LLM Key / 地址 / 模型是否可用
  python main.py --backfill-categories    给存量记录补业务分类（升级后跑一次）
  python main.py --serve                  只启动报告 HTTP 服务
  python main.py --list                   查看数据库最近记录
  python main.py                          常驻：定时调度 + HTTP 服务
""",
    )
    parser.add_argument("--now", action="store_true", help="立即执行一次后退出")
    parser.add_argument("--mock", action="store_true",
                        help="本地测试：使用内置假数据，不发起任何网络请求")
    parser.add_argument("--dry-run", action="store_true", help="生成报告与归档，但不推送企微")
    parser.add_argument("--open", dest="open_report", action="store_true",
                        help="执行完成后用浏览器打开生成的报告")
    parser.add_argument("--serve", action="store_true", help="仅启动报告 HTTP 服务")
    parser.add_argument("--show-config", action="store_true", help="打印当前配置后退出")
    parser.add_argument("--test-llm", action="store_true",
                        help="只发一次最小请求，验证 LLM Key / 地址 / 模型是否可用")
    parser.add_argument("--list", dest="list_db", action="store_true", help="打印数据库最近记录")
    parser.add_argument("--backfill-categories", dest="backfill_categories",
                        action="store_true",
                        help="给存量记录补业务分类（幂等，只处理没有分类的行）")
    parser.add_argument("--model", help="覆盖 LLM_MODEL")
    parser.add_argument("--candidates", type=int, help="覆盖 CANDIDATE_COUNT")
    parser.add_argument("--days", type=int, help="覆盖 SEARCH_DAYS")
    parser.add_argument("--data-dir", help="覆盖 DATA_DIR")
    parser.add_argument("--port", type=int, help="覆盖 HTTP_PORT")
    parser.add_argument("--log-level", help="覆盖 LOG_LEVEL")
    return parser


def settings_from_args(args: argparse.Namespace) -> Settings:
    data_dir = args.data_dir
    if data_dir is None and args.mock:
        # mock 数据不污染真实归档目录
        data_dir = "./data-local"

    return load_settings(
        llm_model=args.model,
        candidate_count=args.candidates,
        search_days=args.days,
        data_dir=Path(data_dir) if data_dir else None,
        http_port=args.port,
        log_level=args.log_level.upper() if args.log_level else None,
        mock_mode=True if args.mock else None,
        dry_run=True if args.dry_run else None,
    )


def _print_config(settings: Settings) -> None:
    print(json.dumps(settings.redacted_dump(), indent=2, ensure_ascii=False))
    print()
    print(f"  数据库:   {settings.db_path}")
    print(f"  报告目录: {settings.reports_dir}")
    print(f"  归档目录: {settings.archive_dir}")
    warnings = settings.validation_warnings()
    if warnings:
        print("\n配置提示:")
        for w in warnings:
            print(f"  ! {w}")


def _test_llm(settings: Settings) -> int:
    """发一次最小 LLM 请求，验证配置是否可用。

    刻意不走完整 Prompt —— 这样失败就一定是连接/鉴权/模型名的问题，
    而不是 Prompt 或 README 内容导致的。
    """
    from ai_analyzer import FatalLLMError, LLMError, extract_json

    print(f"端点:   {settings.llm_base_url}")
    used_up = ExhaustedModelStore(settings.exhausted_models_path).exhausted_models(
        settings.llm_base_url
    )
    print("模型:   " + (" → ".join(
        f"{m}（已用完，跳过）" if m in used_up else m for m in settings.llm_models
    ) or "<未配置>"))
    print(f"协议:   {settings.llm_provider}")
    key = settings.llm_api_key
    print(f"Key:    {'<未配置>' if not key else f'已配置 (长度 {len(key)}, 结尾 ...{key[-4:]})'}")
    print()

    if not key:
        print("❌ LLM_API_KEY 未配置 —— 请在 .env 中填写后重试")
        return 1

    client = LLMClient(
        api_key=key,
        base_url=settings.llm_base_url,
        model=settings.llm_models,
        exhausted_store=ExhaustedModelStore(settings.exhausted_models_path),
        provider=settings.llm_provider,
        timeout=settings.llm_timeout,
        max_tokens=256,
        session=requests.Session(),
    )

    started = datetime.now()
    try:
        reply = client.complete(
            "你是一个测试助手，只输出 JSON。",
            '请原样返回这个 JSON，不要有任何其他内容：{"ok": true, "msg": "连接正常"}',
        )
    except FatalLLMError as exc:
        print(f"❌ 鉴权或配额失败: {exc}")
        print("   → 401 检查 LLM_API_KEY；403 说明配置的模型都没额度或没权限；"
              "402/429 检查余额与限流；"
              "若用的是中转服务，确认 LLM_BASE_URL 结尾是否需要 /v1")
        return 1
    except LLMError as exc:
        print(f"❌ 调用失败: {exc}")
        print("   → 常见原因：LLM_BASE_URL 写错、模型名不存在、网络不通（需要代理）")
        return 1

    elapsed = (datetime.now() - started).total_seconds()
    print(f"✅ 调用成功，耗时 {elapsed:.1f}s，实际使用模型: {client.model}")
    print(f"原始回复: {reply.strip()[:300]}")

    try:
        extract_json(reply)
    except ValueError:
        print("⚠️  该模型未能返回可解析的 JSON。流程仍可运行，但很可能频繁降级；")
        print("   建议换一个指令跟随能力更强的模型。")
        return 0

    print("✅ JSON 解析正常 —— 配置可用，可以执行 --now --dry-run 了")
    return 0


def _print_db(settings: Settings) -> None:
    db = Database(settings.db_path)
    rows = db.recent(20)
    if not rows:
        print("数据库为空。")
        return
    print(f"共 {db.count()} 条记录，最近 {len(rows)} 条：\n")
    print(f"{'日期':<12} {'状态':<9} {'分数':>6}  仓库")
    print("-" * 76)
    for r in rows:
        stamp = (r.get("pushed_at") or r.get("fetched_at") or "")[:10]
        print(f"{stamp:<12} {r['status'] or '-':<9} {r['total_score'] or 0:>6.1f}  {r['repo_name']}")


def _backfill_categories(settings: Settings, client: Any = None) -> int:
    """一次性给存量记录补业务分类。幂等：只处理 category 为空的行。

    加分类功能之前的 95 条记录没有这个字段，报告页只能把它们堆在
    「未分类」里。这里用当初 LLM 分析留下的 ai_summary 重新问一次
    模型，不重新抓仓库 —— 每条几百 token，跑一次就归位。
    """
    from ai_analyzer import FatalLLMError, LLMError, extract_json
    from categories import CATEGORY_LABELS, CATEGORY_PROMPT, normalize_category

    if not settings.llm_api_key:
        print("❌ LLM_API_KEY 未配置 —— 回填需要调用模型，请先在 .env 中填写")
        return 1

    db = Database(settings.db_path)
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, repo_name, description, topics, one_liner, ai_summary "
            "FROM projects WHERE category IS NULL OR category = ''"
        ).fetchall()
    if not rows:
        print("没有待回填的记录 —— 全部已有业务分类。")
        return 0

    print(f"待回填 {len(rows)} 条，开始逐条分类（模型: {', '.join(settings.llm_models)}）")
    if client is None:
        client = LLMClient(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            model=settings.llm_models,
            exhausted_store=ExhaustedModelStore(settings.exhausted_models_path),
            provider=settings.llm_provider,
            timeout=settings.llm_timeout,
            max_tokens=256,
            session=requests.Session(),
        )

    ok = fail = 0
    for i, row in enumerate(rows, 1):
        try:
            summary = json.loads(row["ai_summary"] or "{}")
        except json.JSONDecodeError:
            summary = {}
        tldr = summary.get("tldr") if isinstance(summary, dict) else None
        prompt = (
            CATEGORY_PROMPT
            + f"\n\n## 项目信息\n- 仓库名: {row['repo_name']}"
            + f"\n- 官方描述: {row['description'] or '（无）'}"
            + f"\n- 一句话总结: {row['one_liner'] or '（无）'}"
            + (f"\n- 痛点: {tldr.get('pain', '')}\n- 方案: {tldr.get('solution', '')}"
               if isinstance(tldr, dict) else "")
            + f"\n- Topics: {row['topics'] or '（无）'}"
            + '\n\n只输出 JSON：{"category": "八选一的键名"}'
        )
        try:
            reply = client.complete("你是项目分类助手，只输出 JSON。", prompt)
            cat = normalize_category(extract_json(reply).get("category"))
        except FatalLLMError as exc:
            print(f"❌ 鉴权或配额失败，中止（第 {i} 条）: {exc}")
            return 1
        except (LLMError, ValueError) as exc:
            fail += 1
            print(f"  [{i}/{len(rows)}] {row['repo_name']} 失败: {exc}")
            continue
        with db.connect() as conn:
            conn.execute("UPDATE projects SET category = ? WHERE id = ?", (cat, row["id"]))
        ok += 1
        print(f"  [{i}/{len(rows)}] {row['repo_name']} → {CATEGORY_LABELS[cat]}")

    print(f"\n回填完成：成功 {ok} 条，失败 {fail} 条"
          + ("（失败的下次重跑本命令即可，已成功的不会重复调用）" if fail else ""))
    return 0 if fail == 0 else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = settings_from_args(args)
    except ValidationError as exc:
        # 配置错误不该甩一坨堆栈出来 —— 在容器里那是最难读的失败方式
        print("❌ 配置校验失败，请检查 .env：\n", file=sys.stderr)
        for err in exc.errors():
            field = ".".join(str(p) for p in err["loc"])
            print(f"  {field}: {err['msg']}（当前值: {err.get('input')!r}）", file=sys.stderr)
        return 2

    setup_logging(settings.log_level)

    from config import loaded_env_files

    found = loaded_env_files()
    LOGGER.info("配置来源: %s", " → ".join(found) if found else "（无 .env，全部使用默认值）")

    apply_tls_settings(settings)

    if args.show_config:
        _print_config(settings)
        return 0

    if args.list_db:
        _print_db(settings)
        return 0

    if args.test_llm:
        return _test_llm(settings)

    if args.backfill_categories:
        return _backfill_categories(settings)

    for warning in settings.validation_warnings():
        LOGGER.warning("%s", warning)

    if args.serve:
        import report_server

        report_server.serve_forever(settings.data_dir, settings.http_port,
                                  timezone_name=settings.timezone)
        return 0

    if args.now:
        summary = run_once(settings)
        print()
        print(json.dumps(summary.as_dict(), indent=2, ensure_ascii=False))
        if args.open_report and summary.report_path:
            webbrowser.open(Path(summary.report_path).resolve().as_uri())
        return 0 if summary.ok else 1

    run_scheduler(settings)
    return 0


if __name__ == "__main__":
    sys.exit(main())
