"""运行记录（runs 表）与首页「运行概况」。"""

from __future__ import annotations

import threading
import urllib.request
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

import report_server
from config import Settings
from db import Database
from main import run_once

REPORT_DATE = date(2026, 8, 12)


@pytest.fixture
def mock_settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        report_base_url="http://nas.local:8080/reports",
        mock_mode=True,
        candidate_count=5,
    )


def test_run_once_records_a_run(mock_settings):
    summary = run_once(mock_settings, report_date=REPORT_DATE)
    runs = Database(mock_settings.db_path).runs()
    assert len(runs) == 1
    run = runs[0]
    assert run["run_date"] == "2026-08-12"
    assert run["ok"] == 1
    assert run["analyzed"] == summary.analyzed > 0
    assert run["pushed_count"] == (1 if summary.pushed and summary.winner else 0)
    assert run["top_score"] is not None


def test_dry_run_is_not_recorded(mock_settings):
    run_once(mock_settings.model_copy(update={"dry_run": True}), report_date=REPORT_DATE)
    assert Database(mock_settings.db_path).runs() == []


def _row(name: str, *, status: str, score: float, fetched_at: str, pushed_at: str | None = None) -> dict:
    return {
        "repo_name": name, "repo_url": f"https://github.com/{name}", "description": "d",
        "one_liner": f"{name} 一句话", "total_score": score, "status": status,
        "fetched_at": fetched_at, "pushed_at": pushed_at, "category": "agents",
    }


@pytest.fixture
def overview_port(tmp_path):
    db = Database(tmp_path / "github_ai_insight.db")
    # 2026-11-30 21:00 UTC = 迪拜 12-01 01:00 —— 第 1 天应是 12-01，不是 11-30
    db.save_project(_row("acme/first", status="pushed", score=86.0,
                         fetched_at="2026-11-30T21:00:00+00:00",
                         pushed_at="2026-11-30T21:05:00+00:00"))
    db.save_project(_row("acme/loser", status="skipped", score=61.0,
                         fetched_at="2026-12-02T08:00:00+00:00"))
    db.record_run({"run_date": "2026-12-02", "ok": 1, "fetched": 40, "analyzed": 5,
                   "pushed_count": 0, "top_score": 61.0, "reason": "最高分 61.0 低于阈值 70.0"})
    srv = report_server.create_server(tmp_path, 0, timezone_name="Asia/Dubai")
    srv.now_fn = lambda: datetime(2026, 12, 4, 7, 0, tzinfo=ZoneInfo("Asia/Dubai"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def _home(port: int) -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
        return resp.read().decode("utf-8")


def test_overview_counts_days_push_rate_and_last_three_days(overview_port):
    body = _home(overview_port)
    assert "运行概况" in body and "第 4 天" in body and "2026-12-01" in body
    # 12-01 ~ 12-03 计 3 天（今天还没跑不计入）：推送 1 天，没推送 2 天，推送率 33%
    assert '<span class="kpi-val">3</span><span class="kpi-lbl">已运行天数' in body
    assert '<span class="kpi-val kpi-amber">2</span><span class="kpi-lbl">没推送的天数' in body
    assert "33%" in body
    days = body[body.index('<ul class="days">'):]
    assert days.index("12月4日") < days.index("12月3日") < days.index("12月2日")
    assert "今天还没跑" in days
    assert "没有运行" in days  # 12-03：运行记录从 12-02 开始，当天却没有记录
    assert "分析了 5 个新项目，最高 61.0 分" in days and "低于阈值" in days
    assert "12月1日" not in days  # 只列最近三天
    # 运行概况在分类卡片之前
    assert body.index("运行概况") < body.index("领域分类")


def test_overview_lists_pushed_project_on_push_day(tmp_path):
    db = Database(tmp_path / "github_ai_insight.db")
    db.save_project(_row("acme/today", status="pushed", score=88.5,
                         fetched_at="2026-12-04T05:00:00+00:00",
                         pushed_at="2026-12-04T05:01:00+00:00"))
    srv = report_server.create_server(tmp_path, 0)
    srv.now_fn = lambda: datetime(2026, 12, 4, 18, 0, tzinfo=ZoneInfo("Asia/Dubai"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        body = _home(srv.server_address[1])
    finally:
        srv.shutdown()
    days = body[body.index('<ul class="days">'):]
    assert "推送 1 个" in days and "acme/today" in days and "88.5" in days
    assert "100%" in body


def test_overview_hidden_without_database(tmp_path):
    srv = report_server.start_background(tmp_path, 0)
    try:
        assert "运行概况" not in _home(srv.server_address[1])
    finally:
        srv.shutdown()


# ---------------------------------------------------------------- 今天这一行：按定时点判断

DXB = ZoneInfo("Asia/Dubai")


def _today_line(tmp_path, *, now: datetime, started: datetime,
                running_since: str | None = None, extra_running: str | None = None) -> str:
    db = Database(tmp_path / "github_ai_insight.db")
    db.save_project(_row("acme/old", status="pushed", score=80.0,
                         fetched_at="2026-12-01T08:00:00+00:00",
                         pushed_at="2026-12-01T08:00:00+00:00"))
    if running_since:
        db.start_run(running_since[:10], running_since)
    if extra_running:
        db.start_run(extra_running[:10], extra_running)
    srv = report_server.create_server(tmp_path, 0, timezone_name="Asia/Dubai", schedule_time="12:00")
    srv.now_fn = lambda: now
    srv.started_at = started
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        body = _home(srv.server_address[1])
    finally:
        srv.shutdown()
    days = body[body.index('<ul class="days">'):]
    return days[: days.index("</li>")], body


def test_before_schedule_says_not_yet(tmp_path):
    line, body = _today_line(tmp_path, now=datetime(2026, 12, 4, 11, 0, tzinfo=DXB),
                             started=datetime(2026, 12, 1, 9, 0, tzinfo=DXB))
    assert "还没到点" in line and "每天 12:00 自动运行，现在 11:00" in line
    # 今天不计入：12-01 ~ 12-03 共 3 天
    assert '<span class="kpi-val">3</span><span class="kpi-lbl">已运行天数' in body


def test_just_after_schedule_says_about_to_run(tmp_path):
    line, _ = _today_line(tmp_path, now=datetime(2026, 12, 4, 12, 2, tzinfo=DXB),
                          started=datetime(2026, 12, 1, 9, 0, tzinfo=DXB))
    assert "即将运行" in line


def test_service_started_after_schedule_missed_today(tmp_path):
    line, body = _today_line(tmp_path, now=datetime(2026, 12, 4, 15, 0, tzinfo=DXB),
                             started=datetime(2026, 12, 4, 13, 30, tzinfo=DXB))
    assert "错过了今天" in line and "13:30 才启动" in line and "python main.py --now" in line
    # 到点没跑的今天计入天数，算一天没推送
    assert '<span class="kpi-val">4</span><span class="kpi-lbl">已运行天数' in body


def test_service_up_since_before_schedule_but_no_run(tmp_path):
    line, _ = _today_line(tmp_path, now=datetime(2026, 12, 4, 15, 0, tzinfo=DXB),
                          started=datetime(2026, 12, 2, 9, 0, tzinfo=DXB))
    assert "到点没跑" in line and "12-02 09:00" in line and "开始执行" in line


def test_run_in_progress(tmp_path):
    line, body = _today_line(tmp_path, now=datetime(2026, 12, 4, 12, 20, tzinfo=DXB),
                             started=datetime(2026, 12, 1, 9, 0, tzinfo=DXB),
                             running_since="2026-12-04T08:00:00+00:00")
    assert "正在运行" in line and "12:00 开始" in line
    assert '<span class="kpi-val">3</span><span class="kpi-lbl">已运行天数' in body


def test_unfinished_run_shows_interrupted(tmp_path):
    _, body = _today_line(tmp_path, now=datetime(2026, 12, 4, 11, 0, tzinfo=DXB),
                          started=datetime(2026, 12, 3, 13, 0, tzinfo=DXB),
                          running_since="2026-12-03T08:00:00+00:00")
    days = body[body.index('<ul class="days">'):]
    assert "运行中断" in days and "12:00 开始运行，但一直没有结束" in days


def test_run_once_failure_still_finishes_the_run_row(mock_settings, monkeypatch):
    import main

    def boom(*_a, **_k):
        raise RuntimeError("炸了")

    monkeypatch.setattr(main, "_run_pipeline", boom)
    with pytest.raises(RuntimeError):
        run_once(mock_settings, report_date=REPORT_DATE)
    run = Database(mock_settings.db_path).runs()[0]
    assert run["finished_at"] and run["ok"] == 0 and "炸了" in run["reason"]
