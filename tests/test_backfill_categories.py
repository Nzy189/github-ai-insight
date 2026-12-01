from __future__ import annotations

import json

from config import Settings
from db import Database
from main import _backfill_categories


class StubClient:
    """替身 LLM 客户端：按顺序吐预设回复，记录收到的 prompt。"""

    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.prompts: list[str] = []

    def complete(self, system: str, user: str) -> str:
        self.prompts.append(user)
        return self.replies.pop(0)


def _settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        report_base_url="http://nas.local:8080/reports",
        timezone="Asia/Dubai",
        llm_api_key="test-key",
    )


def test_backfill_classifies_and_is_idempotent(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings.db_path)
    db.save_project({
        "repo_name": "a/tool", "one_liner": "x", "status": "pushed",
        "ai_summary": json.dumps({"tldr": {"pain": "p", "solution": "s"}},
                                ensure_ascii=False),
    })
    db.save_project({"repo_name": "b/tool", "one_liner": "y", "status": "skipped"})

    stub = StubClient(['{"category": "coding_tools"}', '{"category": "agents"}'])
    assert _backfill_categories(settings, client=stub) == 0

    with db.connect() as conn:
        cats = {r["repo_name"]: r["category"]
                for r in conn.execute("SELECT repo_name, category FROM projects")}
    assert cats == {"a/tool": "coding_tools", "b/tool": "agents"}
    # prompt 带上了存量分析里的痛点/方案，模型不必重新看仓库
    assert "痛点: p" in stub.prompts[0]

    # 幂等：全部已有分类后再跑，不发起任何调用
    assert _backfill_categories(settings, client=StubClient([])) == 0


def test_backfill_counts_failures_without_touching_record(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings.db_path)
    db.save_project({"repo_name": "a/tool", "one_liner": "x", "status": "pushed"})

    stub = StubClient(["完全不是 JSON"])
    assert _backfill_categories(settings, client=stub) == 1

    with db.connect() as conn:
        assert conn.execute("SELECT category FROM projects").fetchone()[0] == ""


def test_backfill_requires_api_key(tmp_path):
    settings = _settings(tmp_path)
    settings = settings.model_copy(update={"llm_api_key": ""})
    assert _backfill_categories(settings) == 1
