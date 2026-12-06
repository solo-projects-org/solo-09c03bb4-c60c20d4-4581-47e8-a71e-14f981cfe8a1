"""样例数据核算结果回归测试（锁定期望值）。"""

from __future__ import annotations

import os
import unittest

from app import importer
from app.outage_logic import analyze_outage, validate_all

SAMPLES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples")


def load_sample():
    with open(os.path.join(SAMPLES, "combined.csv"), encoding="utf-8") as fh:
        tree, outages = importer.parse_combined_csv(fh.read())
    logic_tree = importer.tree_from_nodes(tree.nodes)
    logic_outages = importer.outages_from_rows(outages.outages)
    validate_all(logic_tree, logic_outages)
    return logic_tree, logic_outages


class SampleTests(unittest.TestCase):
    def test_tree_shape(self):
        tree, outages = load_sample()
        self.assertEqual(len(tree.leaves()), 9)
        self.assertEqual(sum(tree.household_count(leaf) for leaf in tree.leaves()), 1140)
        self.assertEqual(len(outages), 9)

    def test_three_week_outage_numbers(self):
        tree, outages = load_sample()
        a = analyze_outage(tree, outages, "O-2601")
        self.assertEqual(a.window, [(29146080, 29176320)])  # 2025-06-01 08:00 起 21 天
        self.assertEqual(a.restored_household_minutes, 4_334_400)
        self.assertEqual(a.still_blocked_household_minutes, 1_411_200)
        # 恢复 + 仍失电 = 190 户 × 30240 分钟
        self.assertEqual(
            a.restored_household_minutes + a.still_blocked_household_minutes,
            190 * 30240,
        )
        blocked_leaves = {li.leaf for li in a.still_blocked_leaves}
        self.assertEqual(blocked_leaves, {"B2a", "B2b1", "B2b2"})
        b2b1 = next(li for li in a.leaves if li.leaf == "B2b1")
        self.assertEqual([bid for bid, _ in b2b1.blockers], ["O-2602", "O-2606"])

    def test_nested_outage_restores_nothing_while_parent_active(self):
        tree, outages = load_sample()
        a = analyze_outage(tree, outages, "O-2602")
        self.assertEqual(a.restored_household_minutes, 0)
        self.assertEqual(a.still_blocked_household_minutes, 1_008_000)
        self.assertEqual([bid for bid, _ in a.leaves[0].blockers], ["O-2601"])
        self.assertEqual(len(a.leaves), 2)  # B2b1, B2b2

    def test_whole_feeder_outage_partial_blocking(self):
        tree, outages = load_sample()
        a = analyze_outage(tree, outages, "O-2606")
        self.assertEqual(a.restored_household_minutes, 792_000)
        self.assertEqual(a.still_blocked_household_minutes, 849_600)
        self.assertEqual(
            a.restored_household_minutes + a.still_blocked_household_minutes,
            1140 * 1440,
        )
        blockers = {bid for li in a.still_blocked_leaves for bid, _ in li.blockers}
        self.assertEqual(blockers, {"O-2601", "O-2605"})


if __name__ == "__main__":
    unittest.main()
