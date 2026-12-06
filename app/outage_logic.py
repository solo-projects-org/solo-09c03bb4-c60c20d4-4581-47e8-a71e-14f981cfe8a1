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
    """
    target = next((o for o in outages if o.outage_id == outage_id), None)
    if target is None:
        raise KeyError(f"未知停运单：{outage_id}")

    if window is None:
        full_window = [target.span]
    else:
        full_window = iv.clip(window, [target.span])
    full_window = iv.normalize(full_window)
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
        still_blocked = blocked

        blockers: List[Tuple[str, List[iv.Interval]]] = []
        for oid in sorted(others_by_id):
            overlap = iv.intersect(others_by_id[oid], still_blocked)
            if overlap:
                blockers.append((oid, overlap))

        analysis.leaves.append(LeafImpact(
            leaf=leaf,
            households=households,
            restored=restored,
            still_blocked=still_blocked,
            blockers=blockers,
        ))

    return analysis
