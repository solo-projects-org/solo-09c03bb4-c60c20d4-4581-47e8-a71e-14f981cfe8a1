"""SQLite 持久化层。

设计要点：
- 只有一个“已提交台账”：outages 表中 status 为 active/withdrawn 的行。
  导入、更正、撤回都在单个 SQLite 事务内完成，失败即回滚，版本号不变。
- 每次成功变更都会递增 ledger_state.version，页面与下载都会显示该版本。
- 读请求通过一个只读事务载入树与全部停运单，保证单次查询/整批下载内部一致。
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Iterator, List, Optional, Sequence

from .outage_logic import Outage, Tree

SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tree_nodes (
    node TEXT PRIMARY KEY,
    parent TEXT,
    households INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS outages (
    outage_id TEXT PRIMARY KEY,
    node TEXT NOT NULL,
    start_min INTEGER NOT NULL,
    end_min INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'withdrawn')),
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (end_min > start_min)
);

CREATE TABLE IF NOT EXISTS outage_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    outage_id TEXT NOT NULL,
    action TEXT NOT NULL,
    from_node TEXT,
    from_start INTEGER,
    from_end INTEGER,
    to_node TEXT,
    to_start INTEGER,
    to_end INTEGER,
    ledger_version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    note TEXT
);

CREATE TABLE IF NOT EXISTS imports (
    import_id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    filename TEXT,
    ledger_version INTEGER NOT NULL,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 树结构索引缓存（跨进程共享）：以树结构哈希为键，保存每个节点的子树
-- 末端数/总户数与有序末端列表。更正/撤回停运单不改树，同一棵树直接复用；
-- 换树产生新哈希、新条目。表内容可随时删除，缺失时按当前树重算并回填。
CREATE TABLE IF NOT EXISTS tree_index_cache (
    tree_hash TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outages_node ON outages(node);
CREATE INDEX IF NOT EXISTS idx_outages_status ON outages(status);
CREATE INDEX IF NOT EXISTS idx_history_outage ON outage_history(outage_id);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def database_path() -> str:
    return os.environ.get("DATABASE_PATH", os.path.join("data", "ledger.db"))


def connect(path: Optional[str] = None) -> sqlite3.Connection:
    path = path or database_path()
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 20000")
    ensure_schema(conn)
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT OR IGNORE INTO ledger_state (id, version, updated_at) VALUES (1, 0, ?)",
        (utc_now(),),
    )


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@contextmanager
def read_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def bump_version(conn: sqlite3.Connection) -> int:
    conn.execute(
        "UPDATE ledger_state SET version = version + 1, updated_at = ? WHERE id = 1",
        (utc_now(),),
    )
    row = conn.execute("SELECT version FROM ledger_state WHERE id = 1").fetchone()
    return int(row["version"])


def current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT version FROM ledger_state WHERE id = 1").fetchone()
    return int(row["version"]) if row else 0


def record_import(
    conn: sqlite3.Connection,
    kind: str,
    filename: Optional[str],
    version: int,
    summary: Dict[str, object],
) -> int:
    cursor = conn.execute(
        "INSERT INTO imports (kind, filename, ledger_version, summary, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (kind, filename, version, json.dumps(summary, ensure_ascii=False), utc_now()),
    )
    return int(cursor.lastrowid)


@dataclass
class LedgerSnapshot:
    version: int
    updated_at: str
    nodes: List[dict]
    outages: List[dict]
    tree: Optional[Tree]

    @property
    def active_outages(self) -> List[dict]:
        return [o for o in self.outages if o["status"] == "active"]

    @property
    def withdrawn_outages(self) -> List[dict]:
        return [o for o in self.outages if o["status"] == "withdrawn"]

    def active_logic_outages(self) -> List[Outage]:
        return [
            Outage(o["outage_id"], o["node"], o["start_min"], o["end_min"])
            for o in self.active_outages
        ]

    def logic_tree(self) -> Optional[Tree]:
        return self.tree


def load_snapshot(conn: sqlite3.Connection) -> LedgerSnapshot:
    with read_transaction(conn):
        state = conn.execute(
            "SELECT version, updated_at FROM ledger_state WHERE id = 1"
        ).fetchone()
        nodes = [dict(row) for row in conn.execute(
            "SELECT node, parent, households FROM tree_nodes ORDER BY node"
        )]
        outages = [dict(row) for row in conn.execute(
            "SELECT outage_id, node, start_min, end_min, status, revision, "
            "created_at, updated_at FROM outages ORDER BY outage_id"
        )]
    tree = None
    if nodes:
        tree = Tree(
            parent={n["node"]: n["parent"] for n in nodes},
            households={n["node"]: int(n["households"]) for n in nodes},
        )
    return LedgerSnapshot(
        version=int(state["version"]) if state else 0,
        updated_at=state["updated_at"] if state else "",
        nodes=nodes,
        outages=outages,
        tree=tree,
    )


def latest_import(conn: sqlite3.Connection) -> Optional[dict]:
    row = conn.execute(
        "SELECT import_id, kind, filename, ledger_version, summary, created_at "
        "FROM imports ORDER BY import_id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    try:
        data["summary"] = json.loads(data["summary"])
    except (TypeError, json.JSONDecodeError):
        data["summary"] = {}
    return data


def outage_history(conn: sqlite3.Connection, outage_id: str) -> List[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT history_id, action, from_node, from_start, from_end, to_node, "
        "to_start, to_end, ledger_version, created_at, note "
        "FROM outage_history WHERE outage_id = ? ORDER BY history_id DESC",
        (outage_id,),
    )]


def recent_history(conn: sqlite3.Connection, limit: int = 12) -> List[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT history_id, outage_id, action, from_node, from_start, from_end, "
        "to_node, to_start, to_end, ledger_version, created_at, note "
        "FROM outage_history ORDER BY history_id DESC LIMIT ?",
        (limit,),
    )]


def tree_exists(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT COUNT(*) AS n FROM tree_nodes").fetchone()
    return bool(row and row["n"])


def has_any_outages(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT COUNT(*) AS n FROM outages").fetchone()
    return bool(row and row["n"])
