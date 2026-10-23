"""端到端流程测试 —— 全部走 mock 组件，零网络。"""

from __future__ import annotations

from datetime import date

import pytest

import main
from config import Settings
from db import Database
from main import build_components, run_once

REPORT_DATE = date(2026, 8, 12)


@pytest.fixture
def mock_settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        report_base_url="http://nas.local:8080/reports",
        mock_mode=True,
        candidate_count=5,
    )


class TestFullRun:
    def test_produces_report_archive_and_push(self, mock_settings):
        s = run_once(mock_settings, report_date=REPORT_DATE)

        assert s.ok is True
        assert s.fetched == 5
        assert s.candidates == 5
        assert s.winner is not None
        assert s.pushed is True

        report = mock_settings.reports_dir / f"2026-08-12-{s.winner.repo.slug}.html"
        assert report.exists()
        assert s.report_path == str(report)
        assert s.report_url.startswith("http://nas.local:8080/reports/")

        archive = mock_settings.archive_dir / "2026-08" / f"2026-08-12-{s.winner.repo.slug}.md"
        assert archive.exists()

    def test_highest_scorer_wins(self, mock_settings):
        s = run_once(mock_settings, report_date=REPORT_DATE)
        # agentmesh 的 mock 评分最高（career 92 / awareness 78 / utility 88，
        # maturity 86 由公式算出），且无外部验证加分
        assert s.winner.repo.full_name == "localstack-ai/agentmesh"
        assert s.winner.total_score == pytest.approx(86.2, abs=0.5)

    def test_all_candidates_persisted(self, mock_settings):
        run_once(mock_settings, report_date=REPORT_DATE)
        db = Database(mock_settings.db_path)
        assert db.count() == 5
        statuses = {r["repo_name"]: r["status"] for r in db.recent(10)}
        assert statuses["localstack-ai/agentmesh"] == "pushed"
        assert statuses["quietlabs/ragfoundry"] == "skipped"

    def test_degraded_candidate_is_handled(self, mock_settings):
        """broken-json/llm-router 的 mock 回复不是 JSON → 应降级但不崩。"""
        run_once(mock_settings, report_date=REPORT_DATE)
        db = Database(mock_settings.db_path)
        rows = {r["repo_name"]: r for r in db.recent(10)}
        assert "broken-json/llm-router" in rows
        assert rows["broken-json/llm-router"]["total_score"] < 60

    def test_out_of_range_scores_clamped(self, mock_settings):
        """edge-cases/promptforge 的 mock 评分越界 → 应被夹紧在 0-100。"""
        run_once(mock_settings, report_date=REPORT_DATE)
        db = Database(mock_settings.db_path)
        rows = {r["repo_name"]: r for r in db.recent(10)}
        record = rows["edge-cases/promptforge"]
        assert 0 <= record["total_score"] <= 100
        assert record["rating"] == 5  # 9 被夹到 5
        assert record["difficulty"] == "medium"  # "MEDIUM-HIGH" 回退

    def test_winner_has_complete_tldr(self, mock_settings):
        s = run_once(mock_settings, report_date=REPORT_DATE)
        t = s.winner.analysis.tldr
        assert t.pain and t.solution and t.fit
        assert len(t.pain) <= 60

    def test_partial_tldr_candidate_falls_back(self, mock_settings):
        """promptforge 的假数据只给了 pain —— solution 回退到 description，fit 留空而非报错。"""
        from ai_analyzer import AIAnalyzer
        from mock_data import MOCK_REPOS, MockLLMClient

        repo = next(r for r in MOCK_REPOS if r.full_name == "edge-cases/promptforge")
        analysis = AIAnalyzer(MockLLMClient()).analyze(repo)

        assert analysis.tldr.pain == "同一个 prompt 三个版本散落各处，改坏了不知道是哪次改的"
        assert analysis.tldr.solution == repo.description == "Prompt versioning and eval harness for teams."
        assert analysis.tldr.fit == ""


class TestDedup:
    def test_second_run_does_not_reanalyze_known_projects(self, mock_settings):
        """第一轮之后，库里见过的都不再抓回来分析 —— 只剩分析失败的那个
        值得重试。当日胜出者换成候补池里的第二名。"""
        first = run_once(mock_settings, report_date=REPORT_DATE)
        second = run_once(mock_settings, report_date=REPORT_DATE)

        assert second.candidates == 1          # 只有 retry 的 llm-router
        assert second.winner.repo.full_name != first.winner.repo.full_name
        assert second.from_backlog is True     # 79.3 的 ragfoundry 从候补池顶上

    def test_pool_eventually_drains(self, mock_settings):
        """5 个 mock 仓库里，够分数的最终都会被推出去，
        低于阈值的被淘汰，然后归于安静。"""
        winners = set()
        for _ in range(8):
            s = run_once(mock_settings, report_date=REPORT_DATE)
            if s.winner:
                winners.add(s.winner.repo.full_name)

        assert {"localstack-ai/agentmesh", "quietlabs/ragfoundry",
                "nano-tools/whisperbox"} <= winners
        assert "edge-cases/promptforge" not in winners, "56 分的项目不该被推出去"

        db = Database(mock_settings.db_path)
        assert db.backlog_size() == 0
        final = run_once(mock_settings, report_date=REPORT_DATE)
        assert final.winner is None
        assert final.ok is True


class TestEmptyStrategy:
    def test_silent_by_default(self, mock_settings):
        for _ in range(5):
            run_once(mock_settings, report_date=REPORT_DATE)
        s = run_once(mock_settings, report_date=REPORT_DATE)
        assert s.pushed is False

    def test_notify_empty_pushes(self, mock_settings):
        for _ in range(5):
            run_once(mock_settings, report_date=REPORT_DATE)
        mock_settings = mock_settings.model_copy(update={"notify_empty": True})
        s = run_once(mock_settings, report_date=REPORT_DATE)
        assert s.pushed is True


class TestDryRun:
    def test_generates_but_does_not_push(self, mock_settings):
        s = run_once(mock_settings.model_copy(update={"dry_run": True}), report_date=REPORT_DATE)
        assert s.pushed is False
        assert s.report_path
        assert s.winner.status == "skipped"

    def test_dry_run_keeps_candidate_eligible(self, mock_settings):
        dry = mock_settings.model_copy(update={"dry_run": True})
        first = run_once(dry, report_date=REPORT_DATE)
        second = run_once(dry, report_date=REPORT_DATE)
        assert second.winner.repo.full_name == first.winner.repo.full_name


class TestFailureModes:
    def test_search_failure_alone_is_tolerated(self, mock_settings, monkeypatch):
        """GitHub 搜索挂了，但 HN / 精选通道还有货 —— 照常出报告，
        这是多通道设计的意义：单通道故障不再等于当天停摆。"""
        from github_client import GitHubError

        comps = build_components(mock_settings)

        def boom(**_):
            raise GitHubError("速率限制")

        monkeypatch.setattr(comps["github"], "search_channels", boom)
        s = run_once(mock_settings, report_date=REPORT_DATE, components=comps)
        assert s.ok is True
        assert s.winner is not None
        assert any("GitHub 搜索" in e for e in s.errors)

    def test_all_channels_failure_is_reported_not_raised(self, mock_settings, monkeypatch):
        """全部通道都颗粒无收且存在报错 —— 必须当作抓取故障上报，
        否则会静默跳过，看起来像「今日无新项目」。"""
        from github_client import GitHubError
        from sources_hn import HNError

        comps = build_components(mock_settings)

        def boom(**_):
            raise GitHubError("速率限制")

        def hn_boom(**_):
            raise HNError("HN 挂了")

        monkeypatch.setattr(comps["github"], "search_channels", boom)
        monkeypatch.setattr(comps["github"], "fetch_repo_metadata", lambda names: [])
        comps["hn_fetch"] = hn_boom
        comps["curated_fetch"] = lambda *a, **k: []
        s = run_once(mock_settings, report_date=REPORT_DATE, components=comps)
        assert s.ok is False
        assert "全部抓取通道失败" in s.reason

    def test_push_failure_marks_failed_but_keeps_report(self, mock_settings):
        from wechat_notifier import PushResult

        comps = build_components(mock_settings)
        comps["notifier"].push_project = lambda *_a, **_k: PushResult(ok=False, message="504")

        s = run_once(mock_settings, report_date=REPORT_DATE, components=comps)
        assert s.pushed is False
        assert s.winner.status == "failed"
        assert (mock_settings.reports_dir).exists()
        assert list(mock_settings.reports_dir.glob("*.html"))

    def test_no_webhook_leaves_candidate_eligible(self, tmp_path):
        """未配置 webhook 时标记 skipped，配好后第二天还能重推。"""
        s = Settings(data_dir=tmp_path / "d", mock_mode=False, wechat_webhook_url="",
                     hn_enabled=False, curated_enabled=False)
        comps = build_components(s)
        from mock_data import MockGitHubClient, MockLLMClient
        from ai_analyzer import AIAnalyzer

        comps["github"] = MockGitHubClient()
        comps["analyzer"] = AIAnalyzer(MockLLMClient())

        result = run_once(s, report_date=REPORT_DATE, components=comps)
        assert result.pushed is False
        assert result.winner.status == "skipped"
        assert Database(s.db_path).is_already_pushed(result.winner.repo.full_name) is False


class TestCLI:
    def test_show_config_exits_zero(self, capsys, tmp_path):
        assert main.main(["--show-config", "--data-dir", str(tmp_path)]) == 0
        assert "candidate_count" in capsys.readouterr().out

    def test_mock_uses_separate_data_dir(self):
        args = main.build_parser().parse_args(["--now", "--mock"])
        assert main.settings_from_args(args).data_dir.name == "data-local"

    def test_cli_overrides_win(self):
        args = main.build_parser().parse_args(["--now", "--candidates", "9", "--model", "x-1"])
        s = main.settings_from_args(args)
        assert s.candidate_count == 9
        assert s.llm_model == "x-1"

    def test_now_mock_runs_end_to_end(self, tmp_path):
        code = main.main(["--now", "--mock", "--data-dir", str(tmp_path / "d")])
        assert code == 0
        assert list((tmp_path / "d" / "reports").glob("*.html"))

    def test_list_on_empty_db(self, capsys, tmp_path):
        assert main.main(["--list", "--data-dir", str(tmp_path)]) == 0
        assert "数据库为空" in capsys.readouterr().out


class TestStartupLlmCheck:
    """常驻启动自检 —— 无论如何都不能阻止容器起来。"""

    def test_skipped_in_mock_mode(self, mock_settings, caplog):
        main._startup_llm_check(mock_settings)
        assert "启动自检" not in caplog.text

    def test_warns_when_key_missing(self, tmp_path, caplog):
        s = Settings(data_dir=tmp_path, mock_mode=False, llm_api_key="")
        main._startup_llm_check(s)
        assert "LLM_API_KEY 未配置" in caplog.text

    def test_can_be_disabled(self, tmp_path, caplog):
        s = Settings(data_dir=tmp_path, mock_mode=False,
                     llm_api_key="sk-x", startup_llm_check=False)
        main._startup_llm_check(s)
        assert caplog.text == ""

    def test_llm_failure_is_logged_not_raised(self, tmp_path, caplog, monkeypatch):
        from ai_analyzer import FatalLLMError

        s = Settings(data_dir=tmp_path, mock_mode=False, llm_api_key="sk-bad")
        monkeypatch.setattr(
            "main.LLMClient.complete",
            lambda *_a, **_k: (_ for _ in ()).throw(FatalLLMError("401 Key 无效")),
        )
        main._startup_llm_check(s)  # 不抛异常即为通过
        assert "启动自检失败" in caplog.text
        assert "401" in caplog.text

    def test_non_json_reply_warns(self, tmp_path, caplog, monkeypatch):
        s = Settings(data_dir=tmp_path, mock_mode=False, llm_api_key="sk-x")
        monkeypatch.setattr("main.LLMClient.complete", lambda *_a, **_k: "我不会输出 JSON")
        main._startup_llm_check(s)
        assert "未返回可解析 JSON" in caplog.text

    def test_success_logs_pass(self, tmp_path, caplog, monkeypatch):
        import logging

        s = Settings(data_dir=tmp_path, mock_mode=False, llm_api_key="sk-x")
        monkeypatch.setattr("main.LLMClient.complete", lambda *_a, **_k: '{"ok": true}')
        with caplog.at_level(logging.INFO, logger="main"):
            main._startup_llm_check(s)
        assert "启动自检通过" in caplog.text


class TestScheduling:
    """调度启动路径 —— 容器常驻模式跑的就是这条，崩了会无限重启。"""

    def test_next_fire_time_is_computable_before_scheduler_starts(self, tmp_path):
        """回归：原来读 scheduler.get_jobs()[0].next_run_time，
        而任务在 start() 之前是 pending、没有该属性，直接 AttributeError。"""
        s = Settings(data_dir=tmp_path, execution_time="12:00", timezone="Asia/Dubai")
        nxt = main.next_fire_time(s)
        assert nxt is not None
        assert nxt.hour == 12 and nxt.minute == 0
        assert str(nxt.tzinfo) == "Asia/Dubai"

    def test_next_fire_time_is_in_the_future(self, tmp_path):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        s = Settings(data_dir=tmp_path, execution_time="03:17", timezone="Asia/Shanghai")
        nxt = main.next_fire_time(s)
        assert nxt > datetime.now(ZoneInfo("Asia/Shanghai"))
        assert (nxt.hour, nxt.minute) == (3, 17)

    def test_scheduler_startup_does_not_raise(self, tmp_path, monkeypatch):
        """把 BlockingScheduler.start 换成 no-op，跑完整个启动路径。
        任何一行崩掉都会在这里暴露，而不是等到 NAS 上无限重启。"""
        from apscheduler.schedulers.blocking import BlockingScheduler

        s = Settings(
            data_dir=tmp_path, mock_mode=True, serve_reports=False,
            execution_time="12:00", timezone="Asia/Dubai",
        )
        monkeypatch.setattr(BlockingScheduler, "start", lambda self, *a, **k: None)
        main.run_scheduler(s)  # 不抛异常即为通过


class TestObsoleteRejection:
    """老掉牙一票否决 —— 去掉时间窗口后，星数榜深处全是停更多年的高星尸体，
    它们在「受欢迎程度」那 25% 上还能拿满分。"""

    def _run_with_verdicts(self, tmp_path, monkeypatch, verdicts):
        """verdicts: {repo_full_name: obsolete_bool}"""
        s = Settings(data_dir=tmp_path / "d", mock_mode=True, candidate_count=3)
        comps = build_components(s)
        analyzer = comps["analyzer"]
        orig = analyzer.analyze

        def patched(repo, *a, **kw):
            analysis = orig(repo, *a, **kw)
            analysis.obsolete = verdicts.get(repo.full_name, False)
            if analysis.obsolete:
                analysis.obsolete_reason = "停更三年，已被后继项目取代"
            return analysis

        monkeypatch.setattr(analyzer, "analyze", patched)
        summary = run_once(s, report_date=REPORT_DATE, components=comps)
        return s, summary

    def _rows(self, settings):
        import sqlite3
        conn = sqlite3.connect(settings.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return {r["repo_name"]: r["status"] for r in
                    conn.execute("SELECT repo_name, status FROM projects")}
        finally:
            conn.close()

    def test_obsolete_project_never_wins_even_with_the_top_score(self, tmp_path, monkeypatch):
        s = Settings(data_dir=tmp_path / "d", mock_mode=True, candidate_count=3)
        comps = build_components(s)
        # 先看不打否决时谁会赢
        baseline = run_once(s, report_date=REPORT_DATE, components=comps)
        champion = baseline.winner.repo.full_name

        s2, summary = self._run_with_verdicts(tmp_path / "again", monkeypatch, {champion: True})
        assert summary.winner is None or summary.winner.repo.full_name != champion

    def test_obsolete_is_recorded_under_its_own_status_not_as_a_low_score(
            self, tmp_path, monkeypatch):
        """要能事后审计有没有误杀 —— 「因为过时被毙」和「因为分低被毙」必须分得开。"""
        s = Settings(data_dir=tmp_path / "d", mock_mode=True, candidate_count=3)
        comps = build_components(s)
        baseline = run_once(s, report_date=REPORT_DATE, components=comps)
        champion = baseline.winner.repo.full_name

        s2, _ = self._run_with_verdicts(tmp_path / "again", monkeypatch, {champion: True})
        assert self._rows(s2)[champion] == "obsolete"

    def test_all_obsolete_means_no_push_not_a_crash(self, tmp_path, monkeypatch):
        s = Settings(data_dir=tmp_path / "d", mock_mode=True, candidate_count=3)
        comps = build_components(s)
        names = [r.full_name for r in comps["github"].search_channels(channels=[], limit=99)] \
            or [r.full_name for r in comps["github"].search_repos(limit=99)]
        s2, summary = self._run_with_verdicts(
            tmp_path / "again", monkeypatch, {n: True for n in names})
        assert summary.pushed is False
        assert set(self._rows(s2).values()) == {"obsolete"}

    def test_archived_repos_are_dropped_before_the_llm_is_called(self, tmp_path, monkeypatch):
        """作者本人已归档 —— 不需要花钱问模型。"""
        from models import Repo
        s = Settings(data_dir=tmp_path / "d", mock_mode=True, candidate_count=3,
                     hn_enabled=False, curated_enabled=False)
        comps = build_components(s)
        analyzed: list[str] = []
        orig = comps["analyzer"].analyze

        def spy(repo, *a, **kw):
            analyzed.append(repo.full_name)
            return orig(repo, *a, **kw)

        live = Repo(full_name="live/one", html_url="u", description="d", stars=100)
        dead = Repo(full_name="dead/two", html_url="u", description="d", stars=9999,
                    archived=True)
        monkeypatch.setattr(comps["github"], "search_channels",
                            lambda **kw: [dead, live])
        monkeypatch.setattr(comps["analyzer"], "analyze", spy)
        run_once(s, report_date=REPORT_DATE, components=comps)
        assert analyzed == ["live/one"]


class TestSearchChannels:
    """抓取通道 —— created:>= 只认创建时间，单通道必然漏掉「早就建好、最近才火」的项目。"""

    def test_both_channels_are_used_by_default(self, tmp_path):
        s = Settings(data_dir=tmp_path / "d", mock_mode=True)
        channels = main.build_search_channels(s)
        assert [(c.days, c.min_stars) for c in channels] == [
            (s.search_days, s.min_stars),
            (s.rising_days, s.rising_min_stars),
        ]

    def test_rising_channel_widens_the_window_and_raises_the_floor(self, tmp_path):
        """两条通道必须真正互补：窗口更宽、门槛更高。
        否则新增的只是一条重复通道，白花 API 配额还是抓不到晚熟项目。"""
        s = Settings(data_dir=tmp_path / "d", mock_mode=True)
        newborn, rising = main.build_search_channels(s)
        assert rising.days > newborn.days
        assert rising.min_stars > newborn.min_stars

    def test_rising_channel_can_be_turned_off(self, tmp_path):
        s = Settings(data_dir=tmp_path / "d", mock_mode=True, rising_enabled=False)
        assert len(main.build_search_channels(s)) == 1

    def test_pipeline_actually_passes_both_channels_to_github(self, tmp_path, monkeypatch):
        s = Settings(data_dir=tmp_path / "d", mock_mode=True, candidate_count=2)
        comps = build_components(s)
        seen = {}
        orig = comps["github"].search_channels

        def spy(**kw):
            seen.update(kw)
            return orig(**kw)

        monkeypatch.setattr(comps["github"], "search_channels", spy)
        run_once(s, report_date=REPORT_DATE, components=comps)
        assert [c.name for c in seen["channels"]] == ["新生", "新星"]


class TestCandidatePool:
    """去重必须在截断之前 —— 否则前 N 名推完后系统就不再发现新项目了。"""

    def _settings(self, tmp_path, **kw):
        return Settings(data_dir=tmp_path / "d", mock_mode=True, candidate_count=2, **kw)

    def test_requests_a_pool_larger_than_candidate_count(self, tmp_path, monkeypatch):
        s = self._settings(tmp_path)
        comps = build_components(s)
        seen = {}
        orig = comps["github"].search_channels

        def spy(**kw):
            seen.update(kw)
            return orig(**kw)

        monkeypatch.setattr(comps["github"], "search_channels", spy)
        run_once(s, report_date=REPORT_DATE, components=comps)
        assert seen["limit"] == 2 * s.candidate_pool_factor

    def test_only_candidate_count_get_analyzed(self, tmp_path):
        """池子大不代表多花 LLM 钱 —— 分析的仍然只有 candidate_count 个。"""
        s = self._settings(tmp_path)
        result = run_once(s, report_date=REPORT_DATE, components=build_components(s))
        assert result.candidates == 2
        assert Database(s.db_path).count() == 2

    def test_lower_ranked_projects_eventually_get_analyzed(self, tmp_path):
        """核心回归：把 star 最高的几个推完之后，排名靠后的要能递补进候选。

        mock 有 5 个仓库、每次只取 2 个候选。修复前是「先按 star 取前 2，
        再剔除推送过的」，所以第 2 轮起候选恒为空 —— 后面 3 个永远进不来。
        断言「全部 5 个最终都进了库」正是在验证这一点。
        """
        s = self._settings(tmp_path)
        for _ in range(6):
            run_once(s, report_date=REPORT_DATE)

        seen = {r["repo_name"] for r in Database(s.db_path).recent(50)}
        expected = {
            "localstack-ai/agentmesh", "quietlabs/ragfoundry", "nano-tools/whisperbox",
            "broken-json/llm-router", "edge-cases/promptforge",
        }
        missing = expected - seen
        assert not missing, f"这些项目从未被分析到: {missing}"
