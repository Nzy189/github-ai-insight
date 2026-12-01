from __future__ import annotations

import urllib.request

import pytest

import report_server


@pytest.fixture
def server(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir(parents=True)
    (reports / "2026-08-12-acme_cool.html").write_text("<h1>报告</h1>", encoding="utf-8")

    srv = report_server.start_background(tmp_path, 0)
    yield srv, srv.server_address[1]
    srv.shutdown()


def _get(port: int, path: str) -> tuple[int, str]:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
        return resp.status, resp.read().decode("utf-8")


def test_health(server):
    _, port = server
    status, body = _get(port, "/health")
    assert status == 200
    assert body == "ok"


def test_index_lists_reports(server):
    """没有数据库时退回按文件列 —— 报告就在磁盘上，不能因为读不到库就当作没有。"""
    _, port = server
    status, body = _get(port, "/")
    assert status == 200
    assert "2026-08-12-acme_cool.html" in body
    assert "数据库不可读" in body


def test_serves_report_file(server):
    _, port = server
    status, body = _get(port, "/reports/2026-08-12-acme_cool.html")
    assert status == 200
    assert "报告" in body


def test_empty_state(tmp_path):
    srv = report_server.start_background(tmp_path, 0)
    try:
        _, body = _get(srv.server_address[1], "/")
        assert "还没有任何记录" in body
    finally:
        srv.shutdown()


def test_index_reads_database(tmp_path):
    """有数据库时按记录渲染：分类卡片、最近报告、候补池折叠区。"""
    from db import Database

    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "2026-08-12-a_win.html").write_text("x", encoding="utf-8")
    db = Database(tmp_path / "github_ai_insight.db")
    db.save_project({
        "repo_name": "a/win", "repo_url": "u", "one_liner": "推送过的项目",
        "total_score": 88.5, "status": "pushed", "llm_model": "glm-5.2",
        "report_path": "/app/data/reports/2026-08-12-a_win.html", "from_backlog": 0,
        "category": "coding_tools",
    }, mark_pushed=True)
    db.save_project({
        "repo_name": "a/wait", "repo_url": "u", "one_liner": "候补里的项目",
        "total_score": 71.0, "status": "skipped", "llm_model": "glm-5.2",
    })

    srv = report_server.start_background(tmp_path, 0)
    try:
        _, body = _get(srv.server_address[1], "/")
    finally:
        srv.shutdown()

    assert "推送过的项目" in body and "候补里的项目" in body
    assert "88.5" in body and "71.0" in body
    assert "glm-5.2" in body
    assert 'href="/reports/2026-08-12-a_win.html"' in body   # 有报告文件才给链接
    assert 'href="/?cat=coding_tools"' in body                # 分类卡片
    assert "AI 编程工具" in body
    assert "候补池" in body and "<details" in body             # 候补池折叠，不再占主位
    assert "当日新项目低于 71.0 分时会从这里顶上" in body


def test_backlog_without_report_links_to_github(tmp_path):
    """候补项目没生成报告，名字至少要能点到项目主页；新窗口打开，且和报告链接区分开。"""
    from db import Database

    (tmp_path / "reports").mkdir()
    db = Database(tmp_path / "github_ai_insight.db")
    db.save_project({
        "repo_name": "a/wait", "repo_url": "https://github.com/a/wait",
        "one_liner": "候补里的项目", "total_score": 71.0, "status": "skipped",
    })
    db.save_project({   # repo_url 不是网址时，按仓库名拼 GitHub 地址
        "repo_name": "b/noise", "repo_url": "javascript:alert(1)",
        "one_liner": "地址异常的项目", "total_score": 60.0, "status": "skipped",
    })

    srv = report_server.start_background(tmp_path, 0)
    try:
        _, body = _get(srv.server_address[1], "/")
    finally:
        srv.shutdown()

    assert 'class="ext" href="https://github.com/a/wait" target="_blank"' in body
    assert 'href="https://github.com/b/noise"' in body
    assert "javascript:" not in body


def test_category_page_filters_and_groups(tmp_path):
    """分类页只显示该分类的报告，按月分组，带返回链接和搜索框。"""
    from db import Database

    (tmp_path / "reports").mkdir()
    for name in ("2026-08-12-a_tool.html", "2026-09-12-b_tool.html",
                 "2026-09-13-a_infra.html"):
        (tmp_path / "reports" / name).write_text("x", encoding="utf-8")
    db = Database(tmp_path / "github_ai_insight.db")

    def row(name, cat, score, stamp, report):
        return {
            "repo_name": name, "repo_url": "u", "one_liner": f"{name} 的一句话",
            "total_score": score, "status": "pushed", "llm_model": "m",
            "category": cat, "report_path": f"/app/data/reports/{report}",
            "pushed_at": stamp, "fetched_at": stamp,
        }

    db.save_project(row("a/tool", "coding_tools", 90.0,
                        "2026-08-12T05:00:00+00:00", "2026-08-12-a_tool.html"))
    db.save_project(row("b/tool", "coding_tools", 80.0,
                        "2026-09-12T05:00:00+00:00", "2026-09-12-b_tool.html"))
    db.save_project(row("a/infra", "llm_infra", 70.0,
                        "2026-09-13T05:00:00+00:00", "2026-09-13-a_infra.html"))

    srv = report_server.start_background(tmp_path, 0)
    try:
        _, body = _get(srv.server_address[1], "/?cat=coding_tools")
    finally:
        srv.shutdown()

    assert "a/tool" in body and "b/tool" in body
    assert "a/infra" not in body                       # 别的分类不串页
    assert "2026年9月" in body and "2026年8月" in body   # 按月分组，新的在前
    assert body.index("2026年9月") < body.index("2026年8月")
    assert 'href="/"' in body                          # 返回首页
    assert "搜索本分类的报告" in body                    # 前端搜索框
    assert 'href="/reports/2026-08-12-a_tool.html"' in body


def test_empty_category_page(tmp_path):
    from db import Database

    (tmp_path / "reports").mkdir()
    Database(tmp_path / "github_ai_insight.db")

    srv = report_server.start_background(tmp_path, 0)
    try:
        _, body = _get(srv.server_address[1], "/?cat=agents")
    finally:
        srv.shutdown()

    assert "这个分类下还没有报告" in body


def test_unknown_category_rejected(tmp_path):
    (tmp_path / "reports").mkdir()
    srv = report_server.start_background(tmp_path, 0)
    try:
        _, body = _get(srv.server_address[1], "/?cat=nope")
    finally:
        srv.shutdown()

    assert "没有这个分类" in body


def test_uncategorized_records_fall_into_other(tmp_path):
    """没有分类的存量记录（回填前）在首页归入「其他」，计数与分类页一致。"""
    from db import Database

    (tmp_path / "reports").mkdir()
    db = Database(tmp_path / "github_ai_insight.db")
    db.save_project({
        "repo_name": "a/old", "repo_url": "u", "one_liner": "老记录",
        "total_score": 60.0, "status": "pushed", "llm_model": "m",
    }, mark_pushed=True)

    srv = report_server.start_background(tmp_path, 0)
    try:
        _, home = _get(srv.server_address[1], "/")
        _, cat = _get(srv.server_address[1], "/?cat=other")
    finally:
        srv.shutdown()

    assert 'href="/?cat=other"' in home and "其他" in home
    assert "a/old" in cat


def test_index_survives_corrupt_database(tmp_path):
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "2026-08-12-x.html").write_text("x", encoding="utf-8")
    (tmp_path / "github_ai_insight.db").write_bytes(b"not a database")

    srv = report_server.start_background(tmp_path, 0)
    try:
        status, body = _get(srv.server_address[1], "/")
    finally:
        srv.shutdown()

    assert status == 200
    assert "2026-08-12-x.html" in body


def test_windows_report_path_still_links_on_posix(tmp_path):
    """库可能是在 Windows 上生成的（report_path 存反斜杠），
    而服务跑在 Linux 容器里 —— 取文件名不能依赖 os.sep。"""
    from db import Database

    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "2026-08-13-a_b.html").write_text("x", encoding="utf-8")
    db = Database(tmp_path / "github_ai_insight.db")
    db.save_project({
        "repo_name": "a/b", "repo_url": "u", "one_liner": "x", "total_score": 90.0,
        "status": "pushed", "report_path": r"data\reports\2026-08-13-a_b.html",
    }, mark_pushed=True)

    srv = report_server.start_background(tmp_path, 0)
    try:
        _, body = _get(srv.server_address[1], "/")
    finally:
        srv.shutdown()

    assert 'href="/reports/2026-08-13-a_b.html"' in body


def test_bento_grid_and_metadata_rendering(tmp_path):
    """新版 3 列方块卡片、顶部导航与评分/星标元数据完整保留。"""
    from db import Database

    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "2026-11-15-org_long-repo-name.html").write_text("x", encoding="utf-8")
    db = Database(tmp_path / "github_ai_insight.db")
    db.save_project({
        "repo_name": "org/long-repo-name",
        "repo_url": "https://github.com/org/long-repo-name",
        "one_liner": "完整展示项目一句话简介",
        "total_score": 83.8,
        "status": "pushed",
        "llm_model": "glm-4.7",
        "stars": 12400,
        "language": "Python",
        "category": "llm_infra",
        "report_path": "/app/data/reports/2026-11-15-org_long-repo-name.html",
        "pushed_at": "2026-11-15T05:00:00+00:00",
    }, mark_pushed=True)

    srv = report_server.start_background(tmp_path, 0)
    try:
        _, home = _get(srv.server_address[1], "/")
        _, cat = _get(srv.server_address[1], "/?cat=llm_infra")
    finally:
        srv.shutdown()

    assert 'class="cards-grid"' in home
    assert "AI Radar" in home
    assert "★ 12.4k" in home
    assert "Python" in home
    assert "高分精选" in home
    assert 'class="cards-grid"' in cat
    assert "完整展示项目一句话简介" in cat
