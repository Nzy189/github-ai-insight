"""SQLite 持久化 — 建表、去重查询、写入。

数据量极小（每天 1-5 条），不做分区/清理，长期保留作历史记录。
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

LOGGER = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_name     TEXT NOT NULL UNIQUE,
    repo_url      TEXT,
    description   TEXT,
    language      TEXT,
    topics        TEXT,
    stars         INTEGER DEFAULT 0,
    ai_summary    TEXT,
    one_liner     TEXT,
    difficulty    TEXT,
    rating        INTEGER,
    total_score   REAL,
    report_path   TEXT,
    fetched_at    TIMESTAMP,
    pushed_at     TIMESTAMP,
    status        TEXT,
    error_message TEXT
);
CREATE INDEX IF NOT EXISTS idx_projects_status ON projects(status);
CREATE INDEX IF NOT EXISTS idx_projects_pushed_at ON projects(pushed_at);
CREATE INDEX IF NOT EXISTS idx_projects_backlog ON projects(status, total_score DESC);
-- 每次流水线运行记一笔（报告首页的运行概况用）。run_date 是调度时区的本地日期。
CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date      TEXT NOT NULL,
    started_at    TIMESTAMP,
    finished_at   TIMESTAMP,          -- 为空 = 还在跑（或中途被打断，没能写完）
    ok            INTEGER DEFAULT 0,
    fetched       INTEGER DEFAULT 0,
    candidates    INTEGER DEFAULT 0,
    analyzed      INTEGER DEFAULT 0,
    pushed_count  INTEGER DEFAULT 0,
    top_score     REAL,
    reason        TEXT,
    error         TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_date ON runs(run_date);
"""

_RUN_COLUMNS = ("run_date", "started_at", "finished_at", "ok", "fetched", "candidates", "analyzed",
                "pushed_count", "top_score", "reason", "error")

# 后加的列。用 ALTER TABLE 补，老库升级时不丢数据。
# 每项都是「事后想查却查不到」的东西：
#   llm_model        换模型后回头对比打分质量，必须知道每条是哪个模型给的分
#   from_backlog     这次推送是当日新项目还是候补池顶上来的
#   report_url       report_path 是容器内路径，对外链接得单独存
#   source           发现通道（newborn/rising/curated/hn）—— 回答「谁发现的它」
#   project_type     类型标签（tool/framework/demo_stunt/…）—— 回答「这是哪类东西」
#   external_signals 外部验证信号 JSON（HN 分数 / 精选来源）—— 回答「谁验证过它」
#   repo_created_at / repo_pushed_at / forks / open_issues
#     候补池还原时要重算 maturity 与渲染仓库信息表，这些字段丢了
#     会让候补项目的成熟度被错算、报告页创建时间显示「—」
#   category        业务分类键（llm_infra/coding_tools/…）—— 回答「它干什么的业务」，
#                   与 project_type（它是什么形态）正交，报告页按它归组
MIGRATIONS: dict[str, str] = {
    "llm_model": "TEXT",
    "from_backlog": "INTEGER DEFAULT 0",
    "report_url": "TEXT",
    "source": "TEXT DEFAULT ''",
    "project_type": "TEXT DEFAULT 'tool'",
    "external_signals": "TEXT DEFAULT '{}'",
    "repo_created_at": "TEXT DEFAULT ''",
    "repo_pushed_at": "TEXT DEFAULT ''",
    "forks": "INTEGER DEFAULT 0",
    "open_issues": "INTEGER DEFAULT 0",
    "category": "TEXT DEFAULT ''",
}

_PUSHED_STATUSES = ("pushed", "degraded")
# 分析过但从未推送出去的项目 —— 候补池。
# 这些记录带着完整的 LLM 分析 JSON，重新拿来推送时无需再调模型。
_BACKLOG_STATUSES = ("skipped", "failed")
# 抓取时要排除的：库里见过的一切。
# 唯独 retry 不在其中 —— 那些是分析失败的，值得再抓回来试一次。
# 不这么做的话，候补池里的项目只要还在搜索窗口内，每天都会被重新调用
# LLM 分析一遍，纯粹烧钱。
_SEEN_STATUSES = ("pushed", "degraded", "skipped", "failed", "rejected", "obsolete")


class Database:
    """轻量 SQLite 封装。每次操作独立开关连接，避免线程亲和问题（调度器线程池）。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            # NAS 可能突然断电。WAL 的崩溃恢复能力远好于默认的 delete journal，
            # 而这个库现在是候补池的唯一副本，损坏的代价比以前高得多。
            # 注意：WAL 不能用在网络文件系统上 —— DATA_DIR 必须是 NAS 本地路径，
            # 不能指向 SMB/NFS 挂载点。失败时退回默认模式而不是让程序起不来。
            try:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                if str(mode).lower() != "wal":
                    LOGGER.warning("无法启用 WAL（当前 %s）—— DATA_DIR 是否在网络挂载上？", mode)
            except sqlite3.Error as exc:
                LOGGER.warning("启用 WAL 失败，沿用默认 journal 模式: %s", exc)
            conn.executescript(SCHEMA)
            self._migrate(conn)
        LOGGER.debug("SQLite 初始化完成: %s", self.path)

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """补齐后加的列。已存在就跳过，可以反复执行。"""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(projects)")}
        for column, decl in MIGRATIONS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE projects ADD COLUMN {column} {decl}")
                LOGGER.info("数据库升级：新增列 %s", column)

    # ------------------------------------------------------------------ 去重

    def is_already_pushed(self, repo_name: str) -> bool:
        """PRD §3.1: full_name 已存在且已推送过 → 跳过。

        degraded 也算推送过（消息已经发出去了），避免第二天重复打扰。
        """
        placeholders = ",".join("?" * len(_PUSHED_STATUSES))
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT 1 FROM projects WHERE repo_name = ? AND status IN ({placeholders}) LIMIT 1",
                (repo_name, *_PUSHED_STATUSES),
            ).fetchone()
        return row is not None

    def filter_new(self, repo_names: list[str]) -> set[str]:
        """批量去重：返回库里没见过的名字集合。

        「见过」= 推送过、在候补池里、或已被低分淘汰。这些都已经有分析结果
        （或已明确不要），没有任何理由再花一次 LLM 调用重新分析。
        只有标记为 retry 的例外 —— 那是分析失败，应该再试。
        """
        if not repo_names:
            return set()
        placeholders = ",".join("?" * len(repo_names))
        status_ph = ",".join("?" * len(_SEEN_STATUSES))
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT repo_name FROM projects "
                f"WHERE repo_name IN ({placeholders}) AND status IN ({status_ph})",
                (*repo_names, *_SEEN_STATUSES),
            ).fetchall()
        seen = {r["repo_name"] for r in rows}
        return {name for name in repo_names if name not in seen}

    # ------------------------------------------------------------------ 写入

    def save_project(self, row: dict[str, Any], *, mark_pushed: bool = False) -> int:
        """UPSERT 一条记录，返回行 id。

        mark_pushed=True 时写入 pushed_at 时间戳（仅当日胜出并推送成功的项目）。
        """
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        payload = dict(row)
        payload["fetched_at"] = payload.get("fetched_at") or now
        payload["pushed_at"] = now if mark_pushed else payload.get("pushed_at")

        columns = list(payload.keys())
        col_sql = ", ".join(columns)
        val_sql = ", ".join(f":{c}" for c in columns)
        update_sql = ", ".join(f"{c}=excluded.{c}" for c in columns if c != "repo_name")

        sql = (
            f"INSERT INTO projects ({col_sql}) VALUES ({val_sql}) "
            f"ON CONFLICT(repo_name) DO UPDATE SET {update_sql}"
        )
        with self.connect() as conn:
            cur = conn.execute(sql, payload)
            if cur.lastrowid:
                return int(cur.lastrowid)
            got = conn.execute(
                "SELECT id FROM projects WHERE repo_name = ?", (payload["repo_name"],)
            ).fetchone()
            return int(got["id"]) if got else -1

    # ------------------------------------------------------------------ 查询

    def best_backlog(self) -> dict[str, Any] | None:
        """候补池里总分最高的一条，没有则返回 None。

        候补池 = 分析过但从未推送出去的项目。每天分析 5 个只推 1 个，
        另外 4 个过了 GitHub 的「近 3 天」搜索窗口就再也不会出现在候选里，
        但它们的完整分析结果还在库里 —— 当天所有新项目都打不过它时就拿它顶上。
        """
        placeholders = ",".join("?" * len(_BACKLOG_STATUSES))
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT * FROM projects WHERE status IN ({placeholders}) "
                f"AND total_score IS NOT NULL "
                f"ORDER BY total_score DESC, stars DESC LIMIT 1",
                _BACKLOG_STATUSES,
            ).fetchone()
        return dict(row) if row else None

    def backlog_size(self) -> int:
        placeholders = ",".join("?" * len(_BACKLOG_STATUSES))
        with self.connect() as conn:
            return int(
                conn.execute(
                    f"SELECT COUNT(*) AS c FROM projects WHERE status IN ({placeholders})",
                    _BACKLOG_STATUSES,
                ).fetchone()["c"]
            )

    def start_run(self, run_date: str, started_at: str) -> int:
        """运行一开始就落一笔（finished_at 为空），页面据此显示「正在运行」；
        进程中途被杀时这条会一直没有 finished_at，页面显示「运行中断」。"""
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO runs (run_date, started_at) VALUES (?, ?)", (run_date, started_at)
            )
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, run: dict[str, Any]) -> None:
        payload = dict(run)
        payload.setdefault("finished_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        cols = [c for c in _RUN_COLUMNS if c in payload and c not in ("run_date", "started_at")]
        with self.connect() as conn:
            conn.execute(
                f"UPDATE runs SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                (*(payload[c] for c in cols), run_id),
            )

    def record_run(self, run: dict[str, Any]) -> None:
        """一次性写入一条已完成的运行记录（测试与补录用）。"""
        payload = dict(run)
        payload.setdefault("finished_at", payload.get("started_at")
                           or datetime.now(timezone.utc).isoformat(timespec="seconds"))
        cols = [c for c in _RUN_COLUMNS if c in payload]
        with self.connect() as conn:
            conn.execute(
                f"INSERT INTO runs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                tuple(payload[c] for c in cols),
            )

    def runs(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY run_date, id").fetchall()
        return [dict(r) for r in rows]

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM projects ORDER BY COALESCE(pushed_at, fetched_at) DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def count(self) -> int:
        with self.connect() as conn:
            return int(conn.execute("SELECT COUNT(*) AS c FROM projects").fetchone()["c"])
