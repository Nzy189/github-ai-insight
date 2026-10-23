"""新信号模块测试 — maturity 公式 / 外部验证加分 / HN 与精选解析 / 通道合并。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from maturity import RepoSignals, compute_maturity
from models import AnalyzedProject, Analysis, Repo, Scores, source_display
from sources_curated import CuratedPick, extract_repo_links
from sources_hn import HNStory, extract_repo_from_url


def iso(days_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def make_repo(**kw) -> Repo:
    defaults = dict(
        full_name="a/b", html_url="u", stars=1000, forks=50,
        created_at=iso(200), pushed_at=iso(3),
    )
    defaults.update(kw)
    return Repo(**defaults)


NOW = datetime.now(timezone.utc)


class TestMaturityFormula:
    """maturity 是确定性公式 —— 这些用例钉死它的关键行为。"""

    def test_mature_tool_scores_high(self):
        """维护勤 + 多贡献者 + 近期 release + fork 比健康 → 高分。"""
        repo = make_repo()
        signals = RepoSignals(contributors=30, latest_release_at=iso(10))
        assert compute_maturity(repo, signals, now=NOW) >= 85

    def test_dead_hype_repo_scores_low(self):
        """停更半年 + 单人 + 无 release + 只围观不 fork ——
        正是 kimi-k3-in-c 这类炫技项目几个月后的样子。"""
        repo = make_repo(pushed_at=iso(200), forks=2)
        signals = RepoSignals(contributors=1, latest_release_at=None)
        assert compute_maturity(repo, signals, now=NOW) <= 35

    def test_newborn_gets_neutral_protection(self):
        """3 天大的项目贡献者必然少、release 必然没有 ——
        不能因此压死新生通道的候选。"""
        repo = make_repo(created_at=iso(3), pushed_at=iso(0), stars=80, forks=4)
        signals = RepoSignals(contributors=2, latest_release_at=None)
        score = compute_maturity(repo, signals, now=NOW)
        assert 45 <= score <= 75

    def test_missing_signals_are_neutral_not_fatal(self):
        """信号请求失败 → None → 中性分，网络抖动不该毁掉评分。"""
        repo = make_repo()
        assert compute_maturity(repo, None, now=NOW) == compute_maturity(
            repo, RepoSignals(), now=NOW
        )

    def test_stale_release_is_distinguished_from_fresh(self):
        repo = make_repo()
        fresh = compute_maturity(
            repo, RepoSignals(contributors=10, latest_release_at=iso(30)), now=NOW
        )
        stale = compute_maturity(
            repo, RepoSignals(contributors=10, latest_release_at=iso(400)), now=NOW
        )
        assert fresh > stale

    def test_fork_star_ratio_rewards_real_usage(self):
        """同样 1000 星，fork 比高（真有人拿去改）比 fork 比低（纯围观）分高。"""
        used = make_repo(forks=150)
        watched = make_repo(forks=5)
        assert compute_maturity(used, None, now=NOW) > compute_maturity(
            watched, None, now=NOW
        )


class TestValidationBonus:
    """外部验证加分 —— 「有人真拿它说事」与「被围观」刻意区分。"""

    def _project(self, signals: dict) -> AnalyzedProject:
        repo = make_repo(external_signals=signals)
        return AnalyzedProject(repo=repo, analysis=Analysis())

    def test_no_signals_no_bonus(self):
        assert self._project({}).validation_bonus == 0

    def test_hn_gives_five(self):
        assert self._project({"hn_points": 128}).validation_bonus == 5

    def test_curated_gives_five(self):
        assert self._project({"curated_by": "GitHubDaily"}).validation_bonus == 5

    def test_both_sources_cap_at_ten(self):
        p = self._project({"hn_points": 128, "curated_by": "GitHubDaily"})
        assert p.validation_bonus == 10

    def test_bonus_counts_into_total(self):
        p = self._project({"hn_points": 128})
        assert p.total_score == pytest.approx(p.analysis.scores.total + 5)

    def test_star_count_alone_gives_no_bonus(self):
        """100k 星也不加分 —— star 已折算进 maturity，围观不重复计分。"""
        p = self._project({"stars": 100_000})
        assert p.validation_bonus == 0


class TestSourceDisplay:
    def test_hn_signal_shown(self):
        repo = make_repo(source="hn",
                         external_signals={"hn_points": 328, "hn_comments": 156})
        assert "Hacker News 328 分讨论" in source_display(repo)

    def test_curated_signal_shown(self):
        repo = make_repo(source="curated", external_signals={"curated_by": "GitHubDaily"})
        assert "GitHubDaily" in source_display(repo)

    def test_plain_search_falls_back_to_channel_label(self):
        assert source_display(make_repo(source="newborn")) == "GitHub 新项目"

    def test_unknown_source_label(self):
        assert source_display(make_repo(source="")) == "GitHub 搜索"


class TestHNLinkExtraction:
    """HN 帖子链接 → owner/repo。抠不出的、非仓库的都要正确排除。"""

    @pytest.mark.parametrize("url,expected", [
        ("https://github.com/owner/repo", "owner/repo"),
        ("https://github.com/Owner/Repo/", "owner/repo"),
        ("https://github.com/owner/repo/blob/main/x.md", "owner/repo"),
        ("https://github.com/owner/repo.git", "owner/repo"),
        # 回归：rstrip(".git") 是字符集不是后缀，曾把 fastapi 剥成 fastap
        ("https://github.com/tiangolo/fastapi", "tiangolo/fastapi"),
        ("https://github.com/huggingface/transformers", "huggingface/transformers"),
        ("https://github.com/orgs/python", None),
        ("https://github.com/topics/ai", None),
        ("https://github.com/features/copilot", None),
        ("https://github.blog/post", None),
        ("https://example.com/x", None),
        ("", None),
    ])
    def test_extraction(self, url, expected):
        assert extract_repo_from_url(url) == expected

    def test_github_official_account_is_not_a_project(self):
        assert extract_repo_from_url("https://github.com/github/roadmap") is None

    @pytest.mark.parametrize("url", [
        # 实测 HN 样本：讨论的是大项目的某个事件，不是推荐项目
        "https://github.com/golang/go/issues/82345",
        "https://github.com/ClickHouse/ClickBench/pull/2165",
        "https://github.com/mitmproxy/mitmproxy/commit/1692344990",
        "https://github.com/php/php-src/releases/tag/php-8.2.35",
    ])
    def test_event_links_are_not_project_recommendations(self, url):
        assert extract_repo_from_url(url) is None

    def test_tree_and_wiki_links_still_count(self):
        assert extract_repo_from_url(
            "https://github.com/maxilevi/project-hedra/tree/pre-ai"
        ) == "maxilevi/project-hedra"


class TestCuratedLinkExtraction:
    def test_extracts_repos_from_markdown(self):
        text = """
        推荐两个项目：[agentmesh](https://github.com/localstack-ai/agentmesh)
        和 https://github.com/quietlabs/ragfoundry 。
        官方页面 https://github.com/features 不算。
        """
        assert extract_repo_links(text) == {
            "localstack-ai/agentmesh", "quietlabs/ragfoundry"
        }

    def test_excludes_the_source_repo_itself(self):
        links = extract_repo_links(
            "见 https://github.com/GitHubDaily/GitHubDaily 与 "
            "https://github.com/foo/bar",
            exclude="GitHubDaily/GitHubDaily",
        )
        assert links == {"foo/bar"}

    def test_empty_text(self):
        assert extract_repo_links("") == set()

    def test_lookalike_domains_are_not_github(self):
        """实测 HelloGitHub README：hellogithub.com/repository/<id> 曾被当成仓库。"""
        text = (
            "https://hellogithub.com/repository/d4aae58ddbf34f0799bf3e8f965e0d70 "
            "<img src='https://abroad.hellogithub.com/v1/widgets/recommend.svg'> "
            "https://api.github.com/repos/a/b "
            "https://www.github.com/real/one"
        )
        assert extract_repo_links(text) == {"real/one"}

    def test_ordered_links_keep_document_order(self):
        from sources_curated import _ordered_repo_links

        text = "https://github.com/zz/first https://github.com/aa/second https://github.com/zz/first"
        assert _ordered_repo_links(text) == ["zz/first", "aa/second"]


class TestHNFetch:
    """HN Algolia 响应解析 —— 用存档样本，零网络。"""

    def _fake_session(self, payload: dict):
        class _Resp:
            ok = True
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return payload

        class _Session:
            def get(self, url, params=None, timeout=None):
                self.url, self.params = url, params
                return _Resp()

        return _Session()

    def test_parses_hits_and_dedupes_by_repo(self):
        from sources_hn import fetch_hn_repos

        payload = {
            "hits": [
                {"title": "T1", "url": "https://github.com/a/b",
                 "points": 30, "num_comments": 5, "objectID": "1"},
                {"title": "T2", "url": "https://github.com/a/b",
                 "points": 90, "num_comments": 40, "objectID": "2"},
                {"title": "T3", "url": "https://github.com/c/d",
                 "points": 50, "num_comments": 12, "objectID": "3"},
                {"title": "T4", "url": "https://example.com/no-github",
                 "points": 99, "num_comments": 1, "objectID": "4"},
            ]
        }
        stories = fetch_hn_repos(days=7, min_points=10,
                                 session=self._fake_session(payload))
        by_repo = {s.repo_full_name: s for s in stories}
        assert set(by_repo) == {"a/b", "c/d"}
        # 同仓库多条帖子 → 取分数最高的那条
        assert by_repo["a/b"].points == 90
        assert by_repo["a/b"].title == "T2"

    def test_min_points_filter_is_sent_to_api(self):
        from sources_hn import fetch_hn_repos

        session = self._fake_session({"hits": []})
        fetch_hn_repos(days=7, min_points=42, session=session)
        assert "points>=42" in session.params["numericFilters"]

    def test_network_error_raises_hn_error(self):
        from sources_hn import HNError, fetch_hn_repos

        class _BadSession:
            def get(self, url, params=None, timeout=None):
                import requests
                raise requests.RequestException("断网")

        with pytest.raises(HNError):
            fetch_hn_repos(session=_BadSession())


class TestCuratedFetch:
    """精选通道：近期提交 → 变更 md → 提取链接。用假 client，零网络。"""

    def _fake_client(self, commits_payload, detail_payloads, raw_texts):
        class _Client:
            def __init__(self):
                self.calls = []

            def get_json(self, url, params=None):
                self.calls.append(url)
                if "/commits?" in url or url.endswith("/commits"):
                    return commits_payload
                return detail_payloads.pop(0)

        client = _Client()

        import sources_curated
        monkeypatch_raw = raw_texts

        def fake_fetch_raw(source, path):
            return monkeypatch_raw.pop(0)

        return client, fake_fetch_raw

    def test_extracts_links_from_recently_changed_files(self, monkeypatch):
        from sources_curated import CuratedSource, fetch_curated_repos

        commits = [{"sha": "abc"}, {"sha": "def"}]
        details = [
            {"files": [{"filename": "docs/issue-42.md"}]},
            {"files": [{"filename": "README.md"}]},
        ]
        raws = [
            "推荐 https://github.com/foo/bar 和 https://github.com/x/y",
            "# HelloGitHub\n\n看 https://github.com/z/w",
        ]
        client, fake_raw = self._fake_client(list(commits), list(details), list(raws))
        monkeypatch.setattr("sources_curated._fetch_raw", fake_raw)

        picks = fetch_curated_repos(
            client,
            sources=(CuratedSource(name="测试源", repo="t/source"),),
            since_iso="2026-10-01T00:00:00Z",
        )
        by_repo = {p.repo_full_name: p.curated_by for p in picks}
        assert by_repo == {"foo/bar": "测试源", "x/y": "测试源", "z/w": "测试源"}

    def test_added_files_win_over_modified_ones(self):
        """实测 HelloGitHub：发新一期的提交顺手改了 24 个旧期刊，
        只该看新增的那期，否则拿到的是几年前的推荐。"""
        from sources_curated import CuratedSource, _recent_markdown_files

        class _Client:
            def get_json(self, url, params=None):
                if url.endswith("/commits"):
                    return [{"sha": "abc"}]
                return {"files": [
                    {"filename": "README.md", "status": "modified"},
                    {"filename": "content/HelloGitHub104.md", "status": "modified"},
                    {"filename": "content/HelloGitHub126.md", "status": "added"},
                ]}

        files = _recent_markdown_files(
            _Client(), CuratedSource(name="t", repo="t/s"), "2026-10-01T00:00:00Z"
        )
        assert files == ["content/HelloGitHub126.md"]

    def test_multi_source_hits_record_all_sources(self, monkeypatch):
        """同一仓库被两个精选源同时推荐 = 更强信号，来源全记。"""
        from sources_curated import CuratedSource, fetch_curated_repos

        class _Client:
            def get_json(self, url, params=None):
                if url.endswith("/commits"):
                    return [{"sha": "abc"}]
                return {"files": [{"filename": "a.md"}]}

        monkeypatch.setattr("sources_curated._fetch_raw",
                            lambda source, path: "https://github.com/foo/bar")
        picks = fetch_curated_repos(
            _Client(),
            sources=(CuratedSource(name="S1", repo="s/one"),
                     CuratedSource(name="S2", repo="s/two")),
            since_iso="2026-10-01T00:00:00Z",
        )
        assert picks == [CuratedPick("foo/bar", "S1,S2")]

    def test_source_failure_does_not_kill_others(self, monkeypatch):
        from github_client import GitHubError
        from sources_curated import CuratedSource, fetch_curated_repos

        class _FailingClient:
            def get_json(self, url, params=None):
                if "s/broken" in url:
                    raise GitHubError("挂了")
                if url.endswith("/commits"):
                    return [{"sha": "abc"}]
                return {"files": [{"filename": "a.md"}]}

        monkeypatch.setattr("sources_curated._fetch_raw",
                            lambda source, path: "https://github.com/foo/bar")
        picks = fetch_curated_repos(
            _FailingClient(),
            sources=(CuratedSource(name="坏源", repo="s/broken"),
                     CuratedSource(name="好源", repo="s/ok")),
            since_iso="2026-10-01T00:00:00Z",
        )
        # 坏源跳过，好源照常产出
        assert [p.curated_by for p in picks] == ["好源"]


class TestMergeChannels:
    """四通道合并 —— 信号并集 + source 优先级。"""

    def test_signals_merged_and_source_upgraded(self):
        from main import _merge_channels

        search_hit = make_repo(full_name="a/b", source="newborn")
        hn_hit = make_repo(full_name="a/b", source="hn",
                           external_signals={"hn_points": 90, "hn_comments": 30})
        curated_hit = make_repo(full_name="a/b", source="curated",
                                external_signals={"curated_by": "GitHubDaily"})

        merged = _merge_channels([[search_hit], [hn_hit], [curated_hit]], limit=10)
        assert len(merged) == 1
        repo = merged[0]
        assert repo.source == "hn"  # 优先级最高的通道
        assert repo.external_signals["hn_points"] == 90
        assert repo.external_signals["curated_by"] == "GitHubDaily"

    def test_interleave_keeps_channel_fairness(self):
        from main import _merge_channels

        search = [make_repo(full_name=f"s/{i}", source="newborn") for i in range(3)]
        hn = [make_repo(full_name=f"h/{i}", source="hn") for i in range(3)]
        merged = _merge_channels([search, hn], limit=4)
        # 交替取样：前四个必须是 s/0, h/0, s/1, h/1
        assert [r.full_name for r in merged] == ["s/0", "h/0", "s/1", "h/1"]
