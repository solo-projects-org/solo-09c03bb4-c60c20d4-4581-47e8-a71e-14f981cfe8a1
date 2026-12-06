"""分组批量核算、两级缓存与下载一致性测试。

覆盖需求：
- 同组（路径上其他生效停运单集合相同）末端只做一次区间核算，成片增加
  同组末端不增加区间核算次数；零户末端照计。
- 汇总 CSV 与逐末端明细 CSV/JSON 同版严格对得上，列与行序不变。
- 树索引（各支路末端数/总户数）跨进程持久化复用；更正/撤回不动树则
  复用，换树产生新条目。
- 按版本的整批核算缓存：导出期间提交不影响在途结果，新下载用新版本。
"""

from __future__ import annotations

import csv
import io
import os
import tempfile
import unittest

from app import db
from app.cache import BatchResultCache, TreeIndexCache
from app.outage_logic import (
    Outage, Tree, TreeIndex, analyze_all, analyze_outage,
)


def wide_tree(k: int) -> Tree:
    """R -> A -> B，B 下 k 个末端；所有末端路径上的停运单集合相同。"""
    parent = {"R": None, "A": "R", "B": "A"}
    households = {"R": 0, "A": 0, "B": 0}
    for i in range(k):
        leaf = f"L{i:05d}"
        parent[leaf] = "B"
        households[leaf] = (i % 7)  # 含 0 户末端
    return Tree(parent=parent, households=households)


WIDE_OUTAGES = [
    Outage("T", "A", 0, 1000),
    Outage("Y", "B", 100, 200),
    Outage("Z", "R", 600, 800),
]


class GroupingEngineTests(unittest.TestCase):
    def test_group_count_constant_as_same_set_leaves_grow(self):
        groups = []
        for k in (5, 50, 500):
            batch = analyze_all(wide_tree(k), WIDE_OUTAGES, targets=["T"])
            groups.append(batch.group_count)
            summary = batch.summaries["T"]
            # 零户末端也计入 affected_leaves
            self.assertEqual(summary.affected_leaves, k)
        self.assertEqual(groups, [1, 1, 1])  # 组数与末端数无关

    def test_group_count_tracks_distinct_path_sets_not_leaf_count(self):
        parent = {"R": None, "A": "R", "B": "A", "C": "A"}
        households = {"R": 0, "A": 0, "B": 0, "C": 0}
        for i in range(300):
            parent[f"B{i}"] = "B"
            households[f"B{i}"] = 1
            parent[f"C{i}"] = "C"
            households[f"C{i}"] = 1
        tree = Tree(parent=parent, households=households)
        outages = [Outage("T", "A", 0, 1000), Outage("Y", "B", 100, 200)]
        batch = analyze_all(tree, outages, targets=["T"])
        self.assertEqual(batch.group_count, 2)  # 600 个末端，只有 2 个分组

    def test_grouped_engine_matches_single_outage_analysis(self):
        tree = wide_tree(40)
        batch = analyze_all(tree, WIDE_OUTAGES)
        for outage in WIDE_OUTAGES:
            single = analyze_outage(tree, WIDE_OUTAGES, outage.outage_id)
            grouped = batch.analyses[outage.outage_id]
            self.assertEqual(
                [(li.leaf, li.households, li.restored, li.still_blocked, li.blockers)
                 for li in single.leaves],
                [(li.leaf, li.households, li.restored, li.still_blocked, li.blockers)
                 for li in grouped.leaves],
            )
            self.assertEqual(single.restored_household_minutes,
                             grouped.restored_household_minutes)
            self.assertEqual(single.still_blocked_household_minutes,
                             grouped.still_blocked_household_minutes)

    def test_zero_household_leaves_still_counted(self):
        tree = Tree(
            parent={"R": None, "A": "R", "L1": "A", "L2": "A", "L3": "A"},
            households={"R": 0, "A": 0, "L1": 0, "L2": 10, "L3": 0},
        )
        batch = analyze_all(tree, [Outage("T", "A", 0, 100)], targets=["T"])
        summary = batch.summaries["T"]
        self.assertEqual(summary.affected_leaves, 3)
        self.assertEqual(summary.restored_household_minutes, 10 * 100)

    def test_overlapping_blockers_counted_once_but_all_ids_kept(self):
        tree = Tree(
            parent={"R": None, "A": "R", "L": "A"},
            households={"R": 0, "A": 0, "L": 5},
        )
        outages = [
            Outage("T", "A", 0, 100),
            Outage("Y", "R", 20, 80),
            Outage("Z", "R", 40, 90),
        ]
        batch = analyze_all(tree, outages, targets=["T"])
        leaf = batch.analyses["T"].leaves[0]
        # 重叠阻断时段并集只计一次：20..90 = 70 分钟
        self.assertEqual(leaf.still_blocked, [(20, 90)])
        self.assertEqual(leaf.still_blocked_household_minutes, 5 * 70)
        # 两张阻断单号都保留，各自附阻断时段
        self.assertEqual([bid for bid, _ in leaf.blockers], ["Y", "Z"])
        self.assertEqual(dict(leaf.blockers)["Y"], [(20, 80)])
        self.assertEqual(dict(leaf.blockers)["Z"], [(40, 90)])


class TreeIndexTests(unittest.TestCase):
    def test_dp_matches_subtree_traversal(self):
        tree = wide_tree(25)
        index = TreeIndex.build(tree)
        for node in tree.parent:
            leaves = tree.subtree_leaves(node)
            self.assertEqual(index.subtree_leaf_count[node], len(leaves))
            self.assertEqual(
                index.subtree_households[node],
                sum(tree.household_count(leaf) for leaf in leaves),
            )
        self.assertEqual(index.leaf_count, 25)
        self.assertEqual(
            index.total_households,
            sum(tree.household_count(leaf) for leaf in tree.leaves()),
        )

    def test_same_structure_same_hash_different_structure_new_hash(self):
        h1 = TreeIndex.build(wide_tree(3)).tree_hash
        h2 = TreeIndex.build(wide_tree(3)).tree_hash
        self.assertEqual(h1, h2)
        other = Tree(
            parent={"R": None, "A": "R", "L": "A"},
            households={"R": 0, "A": 0, "L": 9},
        )
        self.assertNotEqual(h1, TreeIndex.build(other).tree_hash)


class TreeIndexCacheTests(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.conn = db.connect(self.path)
        self.tree = Tree(
            parent={"R": None, "A": "R", "B": "R", "L1": "A", "L2": "B", "L3": "B"},
            households={"R": 0, "A": 0, "B": 0, "L1": 100, "L2": 40, "L3": 0},
        )

    def tearDown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass

    def test_persisted_and_reused_across_connections(self):
        cache1 = TreeIndexCache(lambda: db.connect(self.path))
        first = cache1.get_or_build(self.tree)
        rows = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tree_index_cache"
        ).fetchone()["n"]
        self.assertEqual(rows, 1)

        # 模拟另一个 gunicorn 进程：全新内存层，仅靠 SQLite 持久层命中。
        cache2 = TreeIndexCache(lambda: db.connect(self.path))
        second = cache2.get_or_build(self.tree)
        self.assertEqual(second.tree_hash, first.tree_hash)
        self.assertEqual(second.subtree_leaf_count, first.subtree_leaf_count)
        self.assertEqual(second.subtree_households, first.subtree_households)

    def test_tree_swap_creates_new_cache_entry(self):
        cache = TreeIndexCache(lambda: db.connect(self.path))
        first = cache.get_or_build(self.tree)
        swapped = Tree(
            parent={"R": None, "X": "R", "Q": "X"},
            households={"R": 0, "X": 0, "Q": 7},
        )
        second = cache.get_or_build(swapped)
        self.assertNotEqual(second.tree_hash, first.tree_hash)
        rows = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tree_index_cache"
        ).fetchone()["n"]
        self.assertEqual(rows, 2)
        # 旧树条目仍可复用
        self.assertEqual(cache.get_or_build(self.tree).tree_hash, first.tree_hash)


class BatchResultCacheTests(unittest.TestCase):
    def test_version_keyed_reuse(self):
        calls = {"n": 0}

        def builder():
            calls["n"] += 1
            tree = Tree(
                parent={"R": None, "A": "R", "L": "A"},
                households={"R": 0, "A": 0, "L": 5},
            )
            return analyze_all(tree, [Outage("T", "A", 0, 100)])

        cache = BatchResultCache()
        first = cache.get_or_build(1, builder)
        second = cache.get_or_build(1, builder)
        self.assertIs(first, second)
        self.assertEqual(calls["n"], 1)
        third = cache.get_or_build(2, builder)
        self.assertIsNot(third, first)
        self.assertEqual(calls["n"], 2)


def _read_csv(response) -> list:
    text = response.get_data(as_text=True).lstrip("﻿")
    return list(csv.reader(io.StringIO(text)))


class WebDownloadTests(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        from app.web import create_app
        self.app = create_app({"TESTING": True, "DATABASE_PATH": self.path,
                               "SECRET_KEY": "test"})
        self.client = self.app.test_client()
        self.conn = db.connect(self.path)

    def tearDown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass

    def _upload(self, url, text, filename="f.csv"):
        data = {"file": (io.BytesIO(text.encode("utf-8"), ), filename)}
        return self.client.post(url, data=data, content_type="multipart/form-data")

    def _seed(self):
        combined = (
            "kind,c2,c3,c4,c5\n"
            "tree,R,,0,\n"
            "tree,A,R,0,\n"
            "tree,B,A,0,\n"
            "tree,L1,A,100,\n"
            "tree,L2,B,40,\n"
            "tree,L3,B,0,\n"
            "outage,T,A,0,100\n"
            "outage,Y,B,40,60\n"
        )
        self.assertEqual(self._upload("/import/combined", combined).status_code, 302)

    def test_summary_and_leaf_detail_reconcile_same_version(self):
        self._seed()
        summary_rows = _read_csv(self.client.get("/download/analysis.csv"))
        leaf_rows = _read_csv(self.client.get("/download/analysis_by_leaf.csv"))
        self.assertEqual(
            summary_rows[0],
            ["outage_id", "node", "start_min", "end_min",
             "restored_household_minutes", "still_blocked_household_minutes",
             "affected_leaves", "still_blocked_leaves", "blocking_outages"],
        )
        data = summary_rows[1:]
        detail = leaf_rows[1:]
        header = leaf_rows[0]
        ix = {name: i for i, name in enumerate(header)}

        # 汇总每单一行，按单号排序，零户末端 L3 仍计入 affected_leaves
        self.assertEqual([r[0] for r in data], ["T", "Y"])
        t_row = next(r for r in data if r[0] == "T")
        t_leaves = [r for r in detail if r[0] == "T"]
        self.assertEqual(int(t_row[6]), len(t_leaves))  # affected_leaves
        self.assertEqual(
            int(t_row[4]),
            sum(int(r[ix["restored_household_minutes"]]) for r in t_leaves),
        )
        self.assertEqual(
            int(t_row[5]),
            sum(int(r[ix["still_blocked_household_minutes"]]) for r in t_leaves),
        )
        blocked = [r for r in t_leaves if int(r[ix["still_blocked_minutes"]]) > 0]
        self.assertEqual(int(t_row[7]), len(blocked))  # still_blocked_leaves
        self.assertEqual(t_row[8], "Y")
        # 三个末端（含 0 户 L3）都在明细中
        self.assertEqual(sorted(r[ix["leaf"]] for r in t_leaves),
                         ["L1", "L2", "L3"])

        # JSON 与两个 CSV 同版且数值一致
        import json
        payload = json.loads(self.client.get("/download/analysis.json").data)
        self.assertEqual(payload["ledger_version"], 1)
        t_json = next(a for a in payload["analyses"] if a["outage_id"] == "T")
        self.assertEqual(t_json["restored_household_minutes"], int(t_row[4]))
        self.assertEqual(t_json["still_blocked_household_minutes"], int(t_row[5]))
        self.assertEqual(len(t_json["leaves"]), len(t_leaves))

    def test_tree_index_cache_reused_after_correction_and_withdrawal(self):
        self._seed()
        self.client.get("/download/analysis.csv")  # 预热树索引
        before = self.conn.execute(
            "SELECT tree_hash, payload FROM tree_index_cache"
        ).fetchone()
        self.assertIsNotNone(before)

        # 更正（不动树）：版本递增，树索引条目不变、直接复用
        resp = self.client.post("/outage/T/correct", data={
            "node": "A", "start_min": "0", "end_min": "80"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(db.current_version(self.conn), 2)
        after_correct = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tree_index_cache"
        ).fetchone()["n"]
        self.assertEqual(after_correct, 1)

        # 撤回（不动树）：同样复用
        resp = self.client.post("/outage/Y/withdraw", data={"note": "误报"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(db.current_version(self.conn), 3)
        still_one = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tree_index_cache"
        ).fetchone()["n"]
        self.assertEqual(still_one, 1)

        # 换树：结构变化 -> 新哈希新条目，旧条目保留
        new_tree = (
            "node,parent,households\n"
            "R,,0\nA,R,0\nL1,A,100\nL9,A,7\n"
        )
        self.assertEqual(self._upload("/import/tree", new_tree).status_code, 302)
        self.client.get("/download/analysis.csv")
        entries = self.conn.execute(
            "SELECT tree_hash FROM tree_index_cache"
        ).fetchall()
        self.assertEqual(len(entries), 2)

    def test_export_started_before_commit_keeps_old_version_snapshot(self):
        self._seed()
        snapshot = db.load_snapshot(self.conn)
        cache = self.app.extensions["batch_cache"]

        # 模拟“开算时”固定的 v1 整批结果
        from app.outage_logic import analyze_all
        v1_batch = cache.get_or_build(1, lambda: analyze_all(
            snapshot.tree, snapshot.active_logic_outages(),
            index=self.app.extensions["tree_index_cache"].get_or_build(snapshot.tree),
        ))

        # 导出期间另一请求提交更正 -> 新版本
        self.assertEqual(self.client.post("/outage/T/correct", data={
            "node": "A", "start_min": "0", "end_min": "50"}).status_code, 302)
        self.assertEqual(db.current_version(self.conn), 2)

        # 在途导出仍持 v1 结果；新下载读取 v2 并单独缓存
        self.assertEqual(
            v1_batch.summaries["T"].outage.end, 100,
        )
        new_payload_csv = _read_csv(self.client.get("/download/analysis.csv"))
        t_row = next(r for r in new_payload_csv[1:] if r[0] == "T")
        self.assertEqual(t_row[3], "50")
        self.assertIsNotNone(cache.get(1))
        self.assertIsNotNone(cache.get(2))

    def test_failed_correction_keeps_version_and_cached_result(self):
        self._seed()
        self.client.get("/download/analysis.csv")
        cache = self.app.extensions["batch_cache"]
        v1_before = cache.get(1)
        resp = self.client.post("/outage/T/correct", data={
            "node": "NOPE", "start_min": "0", "end_min": "100"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(db.current_version(self.conn), 1)
        self.assertIs(cache.get(1), v1_before)


if __name__ == "__main__":
    unittest.main()
