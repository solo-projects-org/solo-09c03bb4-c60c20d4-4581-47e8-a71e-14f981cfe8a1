"""停运单复电核算核心逻辑（纯函数，无 Web/数据库依赖）。

术语：
- 树：每个节点有唯一父节点（电源为根，parent 为空），末端（叶）节点带“末端户数”。
- 停运单：outage_id、node、start_min、end_min（UTC 整数分钟，半开 [start, end)）。
- 末端到电源的路径：leaf -> ... -> root。
- 末端失电判据：路径上至少有一张停运单的时段与“关注时段”的交集非空。
  关注时段就是所选原单的时段（半开区间）。
- 选单复电核算：固定其他所有停运单、去掉所选单后：
    * 恢复供电的户分钟 = 该单所辖末端（路径包含该单节点的末端）在原单时段内、
      去掉后恢复供电的户数 × 分钟；
    * 仍失电的末端 = 去掉后仍被路径上其他单阻断的末端，逐段列出仍失电时段，
      并列出在每个仍失电时段阻断其复电的全部其他单号。
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import intervals as iv


class DataError(ValueError):
    """输入数据不合法。"""


@dataclass(frozen=True)
class Outage:
    outage_id: str
    node: str
    start: int
    end: int

    @property
    def span(self) -> iv.Interval:
        return (self.start, self.end)


@dataclass
class Tree:
    parent: Dict[str, Optional[str]]
    households: Dict[str, int]  # 仅末端节点有意义

    def children_of(self) -> Dict[str, List[str]]:
        children: Dict[str, List[str]] = defaultdict(list, {})
        for node, parent in self.parent.items():
            if parent is not None:
                children[parent].append(node)
        return dict(children)

    def leaves(self) -> List[str]:
        children = self.children_of()
        return [node for node in self.parent if node not in children]

    def path_to_root(self, node: str) -> List[str]:
        path: List[str] = []
        seen: Set[str] = set()
        current: Optional[str] = node
        while current is not None:
            if current in seen:
                raise DataError(f"树中存在环（节点 {current}）")
            seen.add(current)
            if current not in self.parent:
                raise DataError(f"未知节点：{current}")
            path.append(current)
            current = self.parent[current]
        return path

    def ancestors(self, node: str) -> Set[str]:
        """包含自身的祖先集合（到根）。"""
        return set(self.path_to_root(node))

    def subtree_leaves(self, node: str) -> List[str]:
        """以 node 为根的子树内所有末端。"""
        if node not in self.parent:
            raise DataError(f"未知节点：{node}")
        children = self.children_of()
        result: List[str] = []
        stack = [node]
        seen: Set[str] = set()
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            kids = children.get(current, [])
            if not kids:
                result.append(current)
            else:
                stack.extend(kids)
        return result

    def household_count(self, node: str) -> int:
        return int(self.households.get(node, 0))


@dataclass(frozen=True)
class TreeIndex:
    """树结构的可复用索引：结构哈希、各节点子树末端数/总户数、末端有序列表。

    - subtree_leaf_count[node] / subtree_households[node] 自底向上 DP 一次算完，
      更正/撤回停运单不改变树结构，同一棵树可跨请求、跨进程复用。
    - tree_hash 只由规范化的 (node,parent,households) 行决定，作为持久化缓存键。
    """

    tree_hash: str
    leaves: Tuple[str, ...]
    subtree_leaf_count: Dict[str, int]
    subtree_households: Dict[str, int]
    leaf_count: int
    total_households: int

    @classmethod
    def build(cls, tree: Tree) -> "TreeIndex":
        check_tree(tree)
        children = tree.children_of()
        leaf_count: Dict[str, int] = {}
        households: Dict[str, int] = {}
        # 后序遍历：先子后父，父节点结果由直接子节点汇总。
        order: List[str] = []
        stack: List[str] = [next(n for n, p in tree.parent.items() if p is None)]
        while stack:
            current = stack.pop()
            order.append(current)
            stack.extend(sorted(children.get(current, ())))
        for current in reversed(order):
            kids = children.get(current)
            if not kids:
                leaf_count[current] = 1
                households[current] = tree.household_count(current)
            else:
                leaf_count[current] = sum(leaf_count[k] for k in kids)
                households[current] = sum(households[k] for k in kids)
        leaves = tuple(node for node in tree.parent if not children.get(node))
        return cls(
            tree_hash=cls.hash_tree(tree),
            leaves=leaves,
            subtree_leaf_count=leaf_count,
            subtree_households=households,
            leaf_count=leaf_count[order[0]],
            total_households=households[order[0]],
        )

    @staticmethod
    def hash_tree(tree: Tree) -> str:
        payload = "\n".join(
            f"{node}\x1f{tree.parent[node] if tree.parent[node] is not None else ''}\x1f"
            f"{tree.household_count(node)}"
            for node in sorted(tree.parent)
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def to_json_dict(self) -> dict:
        return {
            "tree_hash": self.tree_hash,
            "leaves": list(self.leaves),
            "subtree_leaf_count": self.subtree_leaf_count,
            "subtree_households": self.subtree_households,
            "leaf_count": self.leaf_count,
            "total_households": self.total_households,
        }

    @classmethod
    def from_json_dict(cls, data: dict) -> "TreeIndex":
        return cls(
            tree_hash=str(data["tree_hash"]),
            leaves=tuple(data["leaves"]),
            subtree_leaf_count={k: int(v) for k, v in data["subtree_leaf_count"].items()},
            subtree_households={k: int(v) for k, v in data["subtree_households"].items()},
            leaf_count=int(data["leaf_count"]),
            total_households=int(data["total_households"]),
        )


def check_tree(tree: Tree) -> None:
    """校验树结构：唯一根、父节点存在、无环、户数只在末端节点上。"""
    roots = [node for node, parent in tree.parent.items() if parent is None]
    if len(roots) != 1:
        raise DataError(f"单电源馈线树必须恰有一个根（电源）节点，实际 {len(roots)} 个")
    for node, parent in tree.parent.items():
        if parent is not None and parent not in tree.parent:
            raise DataError(f"节点 {node} 的父节点 {parent} 不存在")
    children = tree.children_of()
    for node in tree.parent:
        tree.path_to_root(node)  # 顺带检测环
        if tree.household_count(node) < 0:
            raise DataError(f"节点 {node} 的末端户数不能为负")
        if node in children and tree.household_count(node) > 0:
            raise DataError(f"节点 {node} 不是末端，不应填写末端户数")


def validate_outages(tree: Tree, outages: Sequence[Outage]) -> None:
    ids: Set[str] = set()
    for o in outages:
        if not o.outage_id:
            raise DataError("停运单号不能为空")
        if o.outage_id in ids:
            raise DataError(f"停运单号重复：{o.outage_id}")
        ids.add(o.outage_id)
        if o.node not in tree.parent:
            raise DataError(f"停运单 {o.outage_id} 引用了不存在的节点：{o.node}")
        if o.end <= o.start:
            raise DataError(f"停运单 {o.outage_id} 的结束分钟必须大于开始分钟")


def validate_all(tree: Tree, outages: Sequence[Outage]) -> None:
    check_tree(tree)
    validate_outages(tree, outages)


def index_outages(outages: Iterable[Outage]) -> Dict[str, List[Outage]]:
    by_node: Dict[str, List[Outage]] = defaultdict(list)
    for o in outages:
        by_node[o.node].append(o)
    return dict(by_node)


def parse_minute(value: object, field_name: str) -> int:
    """解析 UTC 整数分钟；允许带正负号，禁止浮点/非数字。"""
    if isinstance(value, bool):
        raise DataError(f"{field_name} 必须是整数分钟")
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        raise DataError(f"{field_name} 不能为空")
    try:
        number = int(text)
    except ValueError:
        raise DataError(f"{field_name} 必须是整数分钟，实际为 {text!r}") from None
    return number


def parse_households(value: object, node: str) -> int:
    if value is None:
        return 0
    text = str(value).strip()
    if not text:
        return 0
    try:
        number = int(text)
    except ValueError:
        raise DataError(f"节点 {node} 的末端户数必须是整数，实际为 {text!r}") from None
    if number < 0:
        raise DataError(f"节点 {node} 的末端户数不能为负")
    return number


@dataclass
class LeafImpact:
    leaf: str
    households: int
    restored: List[iv.Interval]        # 去掉所选单后恢复供电的时段（原单时段内）
    still_blocked: List[iv.Interval]   # 去掉所选单后仍失电的时段
    blockers: List[Tuple[str, List[iv.Interval]]]  # 阻断复电的单号及对应阻断时段

    @property
    def restored_household_minutes(self) -> int:
        return self.households * iv.total_length(self.restored)

    @property
    def still_blocked_household_minutes(self) -> int:
        return self.households * iv.total_length(self.still_blocked)

    def to_dict(self) -> dict:
        return {
            "leaf": self.leaf,
            "households": self.households,
            "restored": [list(x) for x in self.restored],
            "still_blocked": [list(x) for x in self.still_blocked],
            "restored_household_minutes": self.restored_household_minutes,
            "still_blocked_household_minutes": self.still_blocked_household_minutes,
            "blocking_outages": [bid for bid, _ in self.blockers],
            "blocking_details": [
                {"outage_id": bid, "intervals": [list(x) for x in spans]}
                for bid, spans in self.blockers
            ],
        }


@dataclass
class OutageAnalysis:
    outage: Outage
    window: List[iv.Interval]
    leaves: List[LeafImpact] = field(default_factory=list)

    @property
    def restored_household_minutes(self) -> int:
        return sum(li.restored_household_minutes for li in self.leaves)

    @property
    def still_blocked_household_minutes(self) -> int:
        return sum(li.still_blocked_household_minutes for li in self.leaves)

    @property
    def still_blocked_leaves(self) -> List[LeafImpact]:
        return [li for li in self.leaves if li.still_blocked]

    def to_dict(self) -> dict:
        return {
            "outage_id": self.outage.outage_id,
            "node": self.outage.node,
            "start": self.outage.start,
            "end": self.outage.end,
            "window": [list(w) for w in self.window],
            "restored_household_minutes": self.restored_household_minutes,
            "still_blocked_household_minutes": self.still_blocked_household_minutes,
            "leaves": [li.to_dict() for li in self.leaves],
        }


def analyze_outage(
    tree: Tree,
    outages: Sequence[Outage],
    outage_id: str,
    window: Optional[Sequence[iv.Interval]] = None,
) -> OutageAnalysis:
    """核算去掉指定停运单后能恢复供电的户分钟，并列出仍失电末端与阻断单。

    仅核对原单时段（window 默认即该单半开区间，且被裁剪到原单时段内）
    和所辖末端（路径包含该单节点的末端）。

    默认窗口走分组批量引擎（同组末端只做一次区间核算）；显式传入 window
    时保留逐末端的旧实现（仅测试/特殊调用使用）。
    """
    if window is not None:
        return _analyze_outage_with_window(tree, outages, outage_id, window)
    batch = analyze_all(tree, outages, targets=[outage_id])
    if outage_id not in batch.analyses:
        raise KeyError(f"未知停运单：{outage_id}")
    return batch.analyses[outage_id]


def _analyze_outage_with_window(
    tree: Tree,
    outages: Sequence[Outage],
    outage_id: str,
    window: Sequence[iv.Interval],
) -> OutageAnalysis:
    """显式窗口下的逐末端核算（旧实现，窗口会被裁剪到原单时段）。"""
    target = next((o for o in outages if o.outage_id == outage_id), None)
    if target is None:
        raise KeyError(f"未知停运单：{outage_id}")
    full_window = iv.normalize(iv.clip(window, [target.span]))
    if not full_window:
        raise DataError("核对窗口与原单时段无交集")

    by_node = index_outages(outages)
    analysis = OutageAnalysis(outage=target, window=full_window)

    for leaf in tree.subtree_leaves(target.node):
        households = tree.household_count(leaf)
        path = tree.path_to_root(leaf)
        others_by_id: Dict[str, List[iv.Interval]] = {}
        for node in path:
            for o in by_node.get(node, []):
                if o.outage_id == target.outage_id:
                    continue
                spans = iv.intersect([o.span], full_window)
                if spans:
                    others_by_id[o.outage_id] = spans

        blocked = iv.union(others_by_id.values())
        restored = iv.subtract(full_window, blocked)

        blockers: List[Tuple[str, List[iv.Interval]]] = []
        for oid in sorted(others_by_id):
            overlap = iv.intersect(others_by_id[oid], blocked)
            if overlap:
                blockers.append((oid, overlap))

        analysis.leaves.append(LeafImpact(
            leaf=leaf,
            households=households,
            restored=restored,
            still_blocked=blocked,
            blockers=blockers,
        ))
    return analysis


@dataclass
class SummaryRow:
    """每单一行的汇总口径（与 analysis.csv 列一一对应，零户末端照计）。"""

    outage: Outage
    restored_household_minutes: int
    still_blocked_household_minutes: int
    affected_leaves: int
    still_blocked_leaves: int
    blocking_outages: List[str]


@dataclass
class _GroupCalc:
    """一个末端分组的区间核算结果：组内所有末端共享同一套区间与阻断单。"""

    key: frozenset
    leaves: List[str]
    restored: List[iv.Interval]
    still_blocked: List[iv.Interval]
    blockers: List[Tuple[str, List[iv.Interval]]]
    households: int = 0
    restored_household_minutes: int = 0
    still_blocked_household_minutes: int = 0
    blocked_leaf_count: int = 0


@dataclass
class BatchAnalysis:
    """整批核算：逐单 OutageAnalysis 与每单汇总行来自同一次分组计算。"""

    analyses: Dict[str, OutageAnalysis]
    summaries: Dict[str, SummaryRow]
    order: List[str]
    group_count: int  # 实际触发区间核算的分组总数（分组效果的可观测指标）

    def leaf_impact_rows(self) -> List[Tuple[Outage, LeafImpact]]:
        """按传入停运单顺序、每单按末端顺序展开逐末端明细。"""
        rows: List[Tuple[Outage, LeafImpact]] = []
        for outage_id in self.order:
            analysis = self.analyses[outage_id]
            for leaf_impact in analysis.leaves:
                rows.append((analysis.outage, leaf_impact))
        return rows


def analyze_all(
    tree: Tree,
    outages: Sequence[Outage],
    targets: Optional[Sequence[str]] = None,
    index: Optional[TreeIndex] = None,
) -> BatchAnalysis:
    """对一批停运单做分组复电核算。

    分组规则：对目标单 T，所辖末端按“末端→电源路径上除 T 外的生效停运单
    集合”分组。同组末端面对的阻断单与窗口完全相同，因此 union/subtract/
    intersect 等区间核算每组只做一次；成片增加同组末端只增加 O(树深) 的
    集合归并，不增加区间核算次数。零户末端照常入组、照常计数。
    """
    check_tree(tree)
    index = index or TreeIndex.build(tree)
    by_id: Dict[str, Outage] = {o.outage_id: o for o in outages}
    by_node = index_outages(outages)
    children = tree.children_of()

    if targets is None:
        target_ids = [o.outage_id for o in outages]
    else:
        target_ids = list(targets)

    analyses: Dict[str, OutageAnalysis] = {}
    summaries: Dict[str, SummaryRow] = {}
    order: List[str] = []
    total_groups = 0

    for target_id in target_ids:
        target = by_id.get(target_id)
        if target is None:
            raise KeyError(f"未知停运单：{target_id}")
        full_window = iv.normalize([target.span])

        # 自根向下的路径停运单集合 DP（剔除目标单自身）。
        root = next(n for n, p in tree.parent.items() if p is None)
        node_own: Dict[str, frozenset] = {
            node: frozenset(
                o.outage_id for o in by_node.get(node, ())
                if o.outage_id != target_id
            )
            for node in tree.parent
        }
        path_sets: Dict[str, frozenset] = {root: node_own[root]}
        topo: List[str] = [root]
        for node in topo:
            for kid in children.get(node, ()):
                path_sets[kid] = path_sets[node] | node_own[kid]
                topo.append(kid)

        # 所辖末端（保持与 Tree.subtree_leaves 相同的 DFS 顺序）。
        subtree_leaves = tree.subtree_leaves(target.node)
        groups: Dict[frozenset, _GroupCalc] = {}
        group_order: List[frozenset] = []
        for leaf in subtree_leaves:
            key = path_sets[leaf]
            group = groups.get(key)
            if group is None:
                group = _GroupCalc(key=key, leaves=[], restored=[],
                                   still_blocked=[], blockers=[])
                groups[key] = group
                group_order.append(key)
            group.leaves.append(leaf)

        # 每个分组只做一次区间核算。
        blocking_union: Set[str] = set()
        for key in group_order:
            group = groups[key]
            others_by_id: Dict[str, List[iv.Interval]] = {}
            for oid in sorted(key):
                other = by_id[oid]
                spans = iv.intersect([other.span], full_window)
                if spans:
                    others_by_id[oid] = spans
            blocked = iv.union(others_by_id.values())
            restored = iv.subtract(full_window, blocked)
            blockers: List[Tuple[str, List[iv.Interval]]] = []
            for oid in sorted(others_by_id):
                overlap = iv.intersect(others_by_id[oid], blocked)
                if overlap:
                    blockers.append((oid, overlap))
            group.restored = restored
            group.still_blocked = blocked
            group.blockers = blockers
            total_groups += 1
            if blocked:
                blocking_union.update(oid for oid, _ in blockers)
                group.blocked_leaf_count = len(group.leaves)
            restored_len = iv.total_length(restored)
            blocked_len = iv.total_length(blocked)
            group_households = sum(tree.household_count(leaf) for leaf in group.leaves)
            group.households = group_households
            group.restored_household_minutes = group_households * restored_len
            group.still_blocked_household_minutes = group_households * blocked_len

        # 逐末端结果：区间对象在同组内共享，末端顺序与旧实现完全一致。
        analysis = OutageAnalysis(outage=target, window=full_window)
        for leaf in subtree_leaves:
            group = groups[path_sets[leaf]]
            analysis.leaves.append(LeafImpact(
                leaf=leaf,
                households=tree.household_count(leaf),
                restored=group.restored,
                still_blocked=group.still_blocked,
                blockers=group.blockers,
            ))
        analyses[target_id] = analysis

        summaries[target_id] = SummaryRow(
            outage=target,
            restored_household_minutes=sum(g.restored_household_minutes for g in groups.values()),
            still_blocked_household_minutes=sum(
                g.still_blocked_household_minutes for g in groups.values()),
            affected_leaves=index.subtree_leaf_count[target.node],
            still_blocked_leaves=sum(g.blocked_leaf_count for g in groups.values()),
            blocking_outages=sorted(blocking_union),
        )
        order.append(target_id)

    return BatchAnalysis(
        analyses=analyses,
        summaries=summaries,
        order=order,
        group_count=total_groups,
    )
