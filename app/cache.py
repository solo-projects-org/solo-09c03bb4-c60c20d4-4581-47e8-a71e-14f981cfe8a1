"""核算缓存：树结构索引的跨进程持久化 + 按台账版本的整批结果进程内缓存。

两层缓存：

1. TreeIndexCache（树支路末端数/总户数）
   - 第一层：进程内字典（带容量上限与线程锁），命中即返回，零 I/O；
   - 第二层：SQLite 表 tree_index_cache（与台账同一个数据卷），两个
     gunicorn 进程共享；更正/撤回停运单不改树，结构哈希不变，直接复用；
     换树后哈希变化，自动重算并回填新条目。
   - 缓存只存树推导数据，从不存台账版本，回滚或换树都不会读到错配数据。

2. BatchResultCache（整批复电核算）
   - 仅进程内，按“开算时已提交台账的版本号”缓存 BatchAnalysis；
   - 导出期间提交的更正/换树不影响在途导出（导出持有开算时的快照），
     提交后的新下载读取新版本快照、未命中缓存则按新版本重算。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import OrderedDict
from typing import Callable, Optional

from . import db
from .outage_logic import BatchAnalysis, Tree, TreeIndex

TREE_INDEX_CACHE_LIMIT = 16
BATCH_CACHE_LIMIT = 8


class TreeIndexCache:
    """树索引的两级缓存（进程内存 + SQLite 持久化）。"""

    def __init__(self, connection_factory: Callable[[], sqlite3.Connection]):
        self._factory = connection_factory
        self._memory: "OrderedDict[str, TreeIndex]" = OrderedDict()
        self._lock = threading.Lock()

    def get_or_build(self, tree: Tree) -> TreeIndex:
        index = TreeIndex.build(tree)
        tree_hash = index.tree_hash
        with self._lock:
            cached = self._memory.get(tree_hash)
            if cached is not None:
                self._memory.move_to_end(tree_hash)
                return cached

        conn = self._factory()
        try:
            row = conn.execute(
                "SELECT payload FROM tree_index_cache WHERE tree_hash = ?",
                (tree_hash,),
            ).fetchone()
            if row is not None:
                try:
                    persisted = TreeIndex.from_json_dict(json.loads(row["payload"]))
                except (KeyError, TypeError, json.JSONDecodeError):
                    persisted = None
                if persisted is not None and persisted.tree_hash == tree_hash:
                    self._remember(tree_hash, persisted)
                    return persisted
            payload = json.dumps(index.to_json_dict(), ensure_ascii=False)
            # 独立短事务回填；与其他写入冲突时跳过即可（下次仍可重建）。
            try:
                with db.write_transaction(conn):
                    conn.execute(
                        "INSERT OR IGNORE INTO tree_index_cache "
                        "(tree_hash, payload, created_at) VALUES (?, ?, ?)",
                        (tree_hash, payload, db.utc_now()),
                    )
            except sqlite3.Error:
                pass
        finally:
            conn.close()
        self._remember(tree_hash, index)
        return index

    def _remember(self, tree_hash: str, index: TreeIndex) -> None:
        with self._lock:
            self._memory[tree_hash] = index
            self._memory.move_to_end(tree_hash)
            while len(self._memory) > TREE_INDEX_CACHE_LIMIT:
                self._memory.popitem(last=False)


class BatchResultCache:
    """按台账版本缓存整批核算结果（仅进程内，线程安全，LRU）。"""

    def __init__(self, limit: int = BATCH_CACHE_LIMIT):
        self._limit = limit
        self._items: "OrderedDict[int, BatchAnalysis]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, version: int) -> Optional[BatchAnalysis]:
        with self._lock:
            item = self._items.get(version)
            if item is not None:
                self._items.move_to_end(version)
            return item

    def put(self, version: int, result: BatchAnalysis) -> None:
        with self._lock:
            self._items[version] = result
            self._items.move_to_end(version)
            while len(self._items) > self._limit:
                self._items.popitem(last=False)

    def get_or_build(
        self,
        version: int,
        builder: Callable[[], BatchAnalysis],
    ) -> BatchAnalysis:
        cached = self.get(version)
        if cached is not None:
            return cached
        result = builder()
        self.put(version, result)
        return result
