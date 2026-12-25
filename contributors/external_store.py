"""外部平台内容流存储：独立 SQLite 库，不碰 events.db。

存的是「贡献者的跨平台公开内容」：博客 RSS 博文、知乎动态/统计数等。
本质是一堆链接 + 标题 + 摘要，量很小（几百 KB 级），但需要按 login 查、
按时间排序、按 url 去重，SQLite 最合适（标准库自带，零依赖）。

与 events.db 分开的理由：
- events.db 是 GitHub 事件专用、被看板只读打开；
- 外部平台的抓取节奏、失败语义、字段结构都和 GitHub 事件完全不同；
- 分开后彼此独立演进，谁出问题都不互相拖累。
"""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS activities (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    login        TEXT NOT NULL,
    platform     TEXT NOT NULL,   -- blog | zhihu
    kind         TEXT NOT NULL,   -- post | article | answer | pin
    title        TEXT NOT NULL DEFAULT '',
    excerpt      TEXT NOT NULL DEFAULT '',
    url          TEXT NOT NULL,
    published_at TEXT NOT NULL DEFAULT '',  -- 平台原始时间串（显示用）
    published_ts INTEGER NOT NULL DEFAULT 0, -- unix 时间戳（排序用）
    first_seen_at TEXT NOT NULL DEFAULT '',
    UNIQUE(login, platform, url)
);

CREATE TABLE IF NOT EXISTS zhihu_stats (
    login        TEXT PRIMARY KEY,
    name         TEXT NOT NULL DEFAULT '',
    headline     TEXT NOT NULL DEFAULT '',
    answer_count INTEGER NOT NULL DEFAULT 0,
    articles_count INTEGER NOT NULL DEFAULT 0,
    columns_count INTEGER NOT NULL DEFAULT 0,
    question_count INTEGER NOT NULL DEFAULT 0,
    zvideo_count INTEGER NOT NULL DEFAULT 0,
    pins_count   INTEGER NOT NULL DEFAULT 0,
    follower_count INTEGER NOT NULL DEFAULT 0,
    fetched_at   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS insight_watchlist (
    login    TEXT PRIMARY KEY,
    source   TEXT NOT NULL DEFAULT '',  -- 来自哪个月榜/年榜（排查用）
    added_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS insight_analysis (
    login        TEXT PRIMARY KEY,
    summary      TEXT NOT NULL DEFAULT '',   -- 一句话近况总结
    items        TEXT NOT NULL DEFAULT '',   -- JSON 数组：逐条白话动向
    generated_at TEXT NOT NULL DEFAULT '',
    requested_at TEXT NOT NULL DEFAULT ''    -- 非空 = 有用户请求重分析（前端的「已请求更新」状态）
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ExternalStore:
    def __init__(self, path: str):
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA)
        # 迁移：旧库的 insight_analysis 可能缺 requested_at 列
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(insight_analysis)")}
        if "requested_at" not in cols:
            self.conn.execute(
                "ALTER TABLE insight_analysis ADD COLUMN requested_at TEXT NOT NULL DEFAULT ''")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---------- activities ----------

    def upsert_activities(self, login: str, platform: str, items: list) -> int:
        """插入一批内容，按 (login, platform, url) 去重。返回新增条数。"""
        # 预热一条占位：executescript 后让 prepared statement 生效（无实际副作用）
        self.conn.execute("SELECT 1")
        added = 0
        for it in items:
            c = self.conn.execute(
                "INSERT OR IGNORE INTO activities "
                "(login, platform, kind, title, excerpt, url, published_at, "
                "published_ts, first_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (login, platform, it.get("kind", ""), it.get("title", ""),
                 it.get("excerpt", ""), it.get("url", ""),
                 it.get("published_at", ""), it.get("published_ts", 0),
                 _now()),
            )
            added += c.rowcount
        self.conn.commit()
        return added

    def activities_for(self, login: str, limit: int = 20) -> list:
        rows = self.conn.execute(
            "SELECT platform, kind, title, excerpt, url, published_at, published_ts "
            "FROM activities WHERE login=? ORDER BY published_ts DESC, id DESC LIMIT ?",
            (login, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---------- zhihu stats ----------

    def upsert_zhihu_stats(self, login: str, stats: dict) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO zhihu_stats "
            "(login, name, headline, answer_count, articles_count, columns_count, "
            "question_count, zvideo_count, pins_count, follower_count, fetched_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (login, stats.get("name", ""), stats.get("headline", ""),
             stats.get("answer_count", 0), stats.get("articles_count", 0),
             stats.get("columns_count", 0), stats.get("question_count", 0),
             stats.get("zvideo_count", 0), stats.get("pins_count", 0),
             stats.get("follower_count", 0), _now()),
        )
        self.conn.commit()

    def zhihu_stats_for(self, login: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM zhihu_stats WHERE login=?", (login,),
        ).fetchone()
        return dict(row) if row else None

    # ---------- insight watchlist ----------

    def watchlist_logins(self) -> list:
        rows = self.conn.execute(
            "SELECT login FROM insight_watchlist", ).fetchall()
        return [r["login"] for r in rows]

    def add_watchlist(self, login: str, source: str) -> bool:
        """加入分析名单，重复返回 False。"""
        c = self.conn.execute(
            "INSERT OR IGNORE INTO insight_watchlist (login, source, added_at) "
            "VALUES (?,?,?)", (login, source, _now()),
        )
        self.conn.commit()
        return c.rowcount > 0

    # ---------- insight analysis ----------

    def save_insight(self, login: str, summary: str, items: list) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO insight_analysis "
            "(login, summary, items, generated_at, requested_at) VALUES (?,?,?,?,'')",
            (login, summary, json.dumps(items, ensure_ascii=False), _now()),
        )
        self.conn.commit()

    def insight_for(self, login: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT login, summary, items, generated_at, requested_at FROM insight_analysis "
            "WHERE login=?", (login,),
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        try:
            d["items"] = json.loads(d.get("items") or "[]")
        except json.JSONDecodeError:
            d["items"] = []
        return d

    def set_requested(self, login: str) -> None:
        """标记某人有「待更新」请求（前端据此显示「已请求更新」）。"""
        self.conn.execute(
            "INSERT INTO insight_analysis (login, summary, items, generated_at, requested_at) "
            "VALUES (?, '', '[]', '', ?) "
            "ON CONFLICT(login) DO UPDATE SET requested_at=excluded.requested_at",
            (login, _now()),
        )
        self.conn.commit()

    def recent_insights(self, login: str, n: int = 3) -> list:
        """最近 n 次分析（用于 LLM 记忆层）。当前只有最新一条，所以返回 0~1 条。"""
        row = self.insight_for(login)
        return [row] if row else []