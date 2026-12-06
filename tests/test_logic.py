"""核心逻辑与持久化单元测试。运行：python -m unittest discover -s tests -v"""

from __future__ import annotations

import os
import tempfile
import unittest

from app import db, importer, intervals as iv
from app.outage_logic import (
    DataError, Outage, Tree, analyze_outage, check_tree, validate_outages,
)


def make_tree() -> Tree:
    # 电源 S -> A -> {L1(100户), B -> {L2(40户), L3(10户)}}
    return Tree(
        parent={"S": None, "A": "S", "B": "A", "L1": "A", "L2": "B", "L3": "B"},
        households={"S": 0, "A": 0, "B": 0, "L1": 100, "L2": 40, "L3": 10},
    )


class IntervalTests(unittest.TestCase):
    def test_normalize_merges(self):
        self.assertEqual(iv.normalize([(5, 10), (1, 3), (3, 5), (20, 20)]),
                         [(1, 10)])

    def test_subtract(self):
        self.assertEqual(iv.subtract([(0, 100)], [(10, 20), (30, 40)]),
                         [(0, 10), (20, 30), (40, 100)])
        self.assertEqual(iv.subtract([(0, 10)], [(0, 10)], ), [])
        self.assertEqual(iv.subtract([(0, 10)], [(5, 20)]), [(0, 5)])

    def test_intersect_touching_is_empty(self):
        self.assertEqual(iv.intersect([(0, 10)], [(10, 20)]), [])
        self.assertEqual(iv.intersect([(0, 10)], [(9, 20)]), [(9, 10)])

    def test_long_span_no_float(self):
        # 数周区间：整数分钟，精确运算
        self.assertEqual(iv.total_length([(29145600, 29176320)]), 30720)


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        self.tree = make_tree()

    def test_single_outage_restores_everything(self):
        outages = [Outage("X", "A", 100, 200)]
        analysis = analyze_outage(self.tree, outages, "X")
        self.assertEqual(analysis.restored_household_minutes, 150 * 100)
        self.assertEqual(analysis.still_blocked_household_minutes, 0)
        self.assertEqual(len(analysis.leaves), 3)

    def test_other_outage_blocks_part(self):
        outages = [Outage("X", "A", 0, 100), Outage("Y", "B", 50, 150)]
        analysis = analyze_outage(self.tree, outages, "X")
        # L2/L3 (50 户) 去掉 X 后 50..100 仍被 Y 阻断；L1 全部恢复
        self.assertEqual(analysis.still_blocked_household_minutes, 50 * 50)
        self.assertEqual(analysis.restored_household_minutes, 100 * 100 + 50 * 50)
        blocked = {li.leaf: li for li in analysis.still_blocked_leaves}
        self.assertEqual(set(blocked), {"L2", "L3"})
        self.assertEqual(blocked["L2"].blockers, [("Y", [(50, 100)])])

    def test_leaf_level_outage_does_not_touch_siblings(self):
        outages = [Outage("X", "L2", 10, 20)]
        analysis = analyze_outage(self.tree, outages, "X")
        self.assertEqual([li.leaf for li in analysis.leaves], ["L2"])
        self.assertEqual(analysis.restored_household_minutes, 40 * 10)

    def test_blockers_listed_per_still_blocked_interval(self):
        outages = [
            Outage("X", "A", 0, 100),
            Outage("Y", "B", 10, 30),
            Outage("Z", "L2", 20, 60),
        ]
        analysis = analyze_outage(self.tree, outages, "X")
        l2 = next(li for li in analysis.leaves if li.leaf == "L2")
        self.assertEqual(l2.still_blocked, [(10, 60)])
        # Y 覆盖 [10,30)，Z 覆盖 [20,60)；Z 在 30..60 独立阻断
        self.assertEqual([b for b, _ in l2.blockers], ["Y", "Z"])
        spans = dict(l2.blockers)
        self.assertEqual(spans["Y"], [(10, 30)])
        self.assertEqual(spans["Z"], [(20, 60)])
        l3 = next(li for li in analysis.leaves if li.leaf == "L3")  # 不在 L2 下，仅受 Y
        self.assertEqual(l3.still_blocked, [(10, 30)])
        self.assertEqual([b for b, _ in l3.blockers], ["Y"])

    def test_window_is_limited_to_original_span(self):
        outages = [Outage("X", "A", 0, 100), Outage("Y", "A", 50, 150)]
        analysis = analyze_outage(self.tree, outages, "X", window=[(60, 200)])
        self.assertEqual(analysis.window, [(60, 100)])
        self.assertEqual(analysis.restored_household_minutes, 0)  # 60..100 全被 Y 挡住
        self.assertEqual(analysis.still_blocked_household_minutes, 150 * 40)

    def test_out_of_scope_outage_ignored(self):
        # 单在 L1 子树上，不应影响 B 子树
        outages = [Outage("X", "A", 0, 100), Outage("Z", "L1", 0, 100)]
        analysis = analyze_outage(self.tree, outages, "X")
        # L1 仍被 Z 阻断，B 子树恢复
        self.assertEqual(analysis.restored_household_minutes, 50 * 100)

    def test_validation_errors(self):
        with self.assertRaises(DataError):
            validate_outages(self.tree, [Outage("X", "NOPE", 0, 10)])
        with self.assertRaises(DataError):
            validate_outages(self.tree, [Outage("X", "A", 10, 10)])
        with self.assertRaises(DataError):
            validate_outages(self.tree, [Outage("X", "A", 0, 10), Outage("X", "A", 0, 10)])
        bad = Tree(parent={"S": None, "A": "S", "B": "A"}, households={"A": 5})
        # 有子节点的非末端不应填户数
        with self.assertRaises(DataError):
            check_tree(bad)

    def test_cycle_detected(self):
        cyclic = Tree(parent={"S": None, "A": "B", "B": "A"}, households={})
        with self.assertRaises(DataError):
            check_tree(cyclic)

    def test_two_roots_rejected(self):
        with self.assertRaises(DataError):
            check_tree(Tree(parent={"S": None, "T": None}, households={}))


class ImporterTests(unittest.TestCase):
    def test_tree_headers_cn_and_en(self):
        en = "node,parent,households\nS,,0\nA,S,10\n"
        parsed = importer.parse_tree_csv(en)
        self.assertEqual(parsed.nodes[1]["node"], "A")
        cn = "节点,父节点,末端户数\nS,,0\nA,S,10\n"
        parsed_cn = importer.parse_tree_csv(cn)
        self.assertEqual(parsed_cn.nodes[1]["households"], 10)

    def test_outage_headers_cn(self):
        text = "单号,节点,起分钟,止分钟\nX,A,0,100\n"
        parsed = importer.parse_outage_csv(text)
        self.assertEqual(parsed.outages[0]["outage_id"], "X")

    def test_bad_rows_rejected(self):
        with self.assertRaises(DataError):
            importer.parse_outage_csv("outage_id,node,start_min,end_min\nX,A,10,5\n")
        with self.assertRaises(DataError):
            importer.parse_tree_csv("node,parent,households\nS,,0\nS,S,0\n")

    def test_detect_kind(self):
        self.assertEqual(importer.detect_kind("node,parent,households\nS,,0\n"), "tree")
        self.assertEqual(importer.detect_kind(
            "outage_id,node,start_min,end_min\nX,A,0,10\n"), "outage")
        self.assertEqual(importer.detect_kind(
            "kind,c2,c3,c4\noutage,X,A,0,10\n"), "combined")


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.path = tempfile.mktemp(suffix=".db")
        self.conn = db.connect(self.path)
        self.tree_nodes = [
            {"node": "S", "parent": None, "households": 0},
            {"node": "A", "parent": "S", "households": 0},
            {"node": "L1", "parent": "A", "households": 100},
            {"node": "B", "parent": "S", "households": 0},
            {"node": "L2", "parent": "B", "households": 40},
        ]
        self.outages = [
            {"outage_id": "X", "node": "A", "start_min": 0, "end_min": 100},
            {"outage_id": "Y", "node": "B", "start_min": 0, "end_min": 50},
        ]

    def tearDown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass

    def test_version_and_snapshot(self):
        from app.web import import_tree, import_outages
        self.assertEqual(db.current_version(self.conn), 0)
        v1 = import_tree(self.conn, self.tree_nodes, "tree.csv")
        self.assertEqual(v1, 1)
        v2 = import_outages(self.conn, self.outages, "out.csv")
        self.assertEqual(v2, 2)
        snap = db.load_snapshot(self.conn)
        self.assertEqual(snap.version, 2)
        self.assertEqual(len(snap.active_outages), 2)
        self.assertEqual(len(snap.nodes), 5)

    def test_withdraw_and_correct_bump_version(self):
        from app.web import import_tree, import_outages, correct_outage, withdraw_outage
        import_tree(self.conn, self.tree_nodes, "tree.csv")
        import_outages(self.conn, self.outages, "out.csv")
        v = withdraw_outage(self.conn, "Y")
        self.assertEqual(v, 3)
        v = correct_outage(self.conn, "X", "A", 10, 90)
        self.assertEqual(v, 4)
        snap = db.load_snapshot(self.conn)
        x = next(o for o in snap.outages if o["outage_id"] == "X")
        self.assertEqual((x["start_min"], x["end_min"]), (10, 90))
        self.assertEqual(x["revision"], 2)

    def test_failed_correction_keeps_ledger(self):
        from app.web import import_tree, import_outages, correct_outage
        import_tree(self.conn, self.tree_nodes, "tree.csv")
        import_outages(self.conn, self.outages, "out.csv")
        before = db.load_snapshot(self.conn)
        with self.assertRaises(DataError):
            correct_outage(self.conn, "X", "L1", 100, 50)  # 止 <= 起
        after = db.load_snapshot(self.conn)
        self.assertEqual(before.version, after.version)
        self.assertEqual(before.outages, after.outages)

    def test_cannot_withdraw_twice(self):
        from app.web import import_tree, import_outages, withdraw_outage
        import_tree(self.conn, self.tree_nodes, "tree.csv")
        import_outages(self.conn, self.outages, "out.csv")
        withdraw_outage(self.conn, "Y")
        with self.assertRaises(DataError):
            withdraw_outage(self.conn, "Y")

    def test_import_outages_merges_by_id(self):
        from app.web import import_tree, import_outages
        import_tree(self.conn, self.tree_nodes, "tree.csv")
        import_outages(self.conn, self.outages, "out.csv")
        updated = [{"outage_id": "X", "node": "A", "start_min": 0, "end_min": 200}]
        v = import_outages(self.conn, updated, "patch.csv")
        snap = db.load_snapshot(self.conn)
        x = next(o for o in snap.outages if o["outage_id"] == "X")
        self.assertEqual(x["end_min"], 200)
        y = next(o for o in snap.outages if o["outage_id"] == "Y")
        self.assertEqual(y["end_min"], 50)  # 未列出的单保持不变


if __name__ == "__main__":
    unittest.main()
