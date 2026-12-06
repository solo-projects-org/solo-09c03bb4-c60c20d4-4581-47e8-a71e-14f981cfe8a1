"""CSV 导入解析与校验。

导入格式（表头为中文或英文均可，UTF-8，逗号分隔，单元格内不得含逗号）：

1) 馈线树节点（kind=tree）
   node,parent,households
   或：节点,父节点,末端户数

2) 停运单（kind=outages）
   outage_id,node,start_min,end_min
   或：单号,节点,起分钟,止分钟

也可使用“带类型列”的合并文件：第一列 kind 为 tree / outage，
其后列按上述顺序排列。示例见 samples/。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .outage_logic import DataError, Outage, Tree, parse_households, parse_minute


TREE_HEADERS_CN = ["节点", "父节点", "末端户数"]
TREE_HEADERS_EN = ["node", "parent", "households"]
OUTAGE_HEADERS_CN = ["单号", "节点", "起分钟", "止分钟"]
OUTAGE_HEADERS_EN = ["outage_id", "node", "start_min", "end_min"]

ALIASES = {
    "node": {"节点", "node", "节点名", "设备"},
    "parent": {"父节点", "parent", "上节点", "上级节点"},
    "households": {"末端户数", "households", "户数", "末端用户数"},
    "outage_id": {"单号", "outage_id", "停运单号", "id"},
    "start_min": {"起分钟", "start_min", "开始分钟", "起始分钟", "start"},
    "end_min": {"止分钟", "end_min", "结束分钟", "end", "终止分钟"},
    "kind": {"kind", "类型"},
}


def _canon_header(header: str) -> Optional[str]:
    cleaned = header.strip().lstrip("﻿").lower()
    for canonical, names in ALIASES.items():
        if cleaned in {n.lower() for n in names}:
            return canonical
    return None


def _read_rows(text: str) -> List[List[str]]:
    buffer = io.StringIO(text)
    reader = csv.reader(buffer)
    rows = []
    for row in reader:
        if not row:
            continue
        if all(not cell.strip() for cell in row):
            continue
        rows.append(row)
    return rows


@dataclass
class ParsedTree:
    nodes: List[dict]


@dataclass
class ParsedOutages:
    outages: List[dict]


def parse_tree_csv(text: str, filename: str = "") -> ParsedTree:
    rows = _read_rows(text)
    if not rows:
        raise DataError("馈线树文件为空")
    header = rows[0]
    canon = [_canon_header(cell) for cell in header]
    expected = ["node", "parent", "households"]
    if canon[:3] != expected:
        raise DataError(
            "馈线树表头应为 node,parent,households（或：节点,父节点,末端户数）；"
            f"实际为 {header!r}"
        )
    nodes: List[dict] = []
    seen: set = set()
    for line_no, row in enumerate(rows[1:], start=2):
        cells = list(row) + [""] * (3 - len(row))
        node = cells[0].strip()
        parent_raw = cells[1].strip()
        parent = parent_raw if parent_raw else None
        households = parse_households(cells[2], node or f"第{line_no}行")
        if not node:
            raise DataError(f"第 {line_no} 行节点名为空")
        if node in seen:
            raise DataError(f"第 {line_no} 行节点重复：{node}")
        if node == parent:
            raise DataError(f"第 {line_no} 行节点 {node} 的父节点不能是自身")
        seen.add(node)
        nodes.append({"node": node, "parent": parent, "households": households})
    if not nodes:
        raise DataError("馈线树没有任何节点")
    return ParsedTree(nodes=nodes)


def parse_outage_csv(text: str, filename: str = "") -> ParsedOutages:
    rows = _read_rows(text)
    if not rows:
        raise DataError("停运单文件为空")
    header = rows[0]
    canon = [_canon_header(cell) for cell in header]
    if canon[:4] != ["outage_id", "node", "start_min", "end_min"]:
        raise DataError(
            "停运单表头应为 outage_id,node,start_min,end_min"
            "（或：单号,节点,起分钟,止分钟）；"
            f"实际为 {header!r}"
        )
    outages: List[dict] = []
    seen: set = set()
    for line_no, row in enumerate(rows[1:], start=2):
        cells = list(row) + [""] * (4 - len(row))
        outage_id = cells[0].strip()
        node = cells[1].strip()
        if not outage_id:
            raise DataError(f"第 {line_no} 行单号为空")
        if not node:
            raise DataError(f"第 {line_no} 行节点为空")
        start = parse_minute(cells[2], f"第 {line_no} 行起分钟")
        end = parse_minute(cells[3], f"第 {line_no} 行止分钟")
        if end <= start:
            raise DataError(f"第 {line_no} 行止分钟必须大于起分钟")
        if outage_id in seen:
            raise DataError(f"第 {line_no} 行单号重复：{outage_id}")
        seen.add(outage_id)
        outages.append({
            "outage_id": outage_id,
            "node": node,
            "start_min": start,
            "end_min": end,
        })
    return ParsedOutages(outages=outages)


def parse_combined_csv(text: str, filename: str = "") -> Tuple[ParsedTree, ParsedOutages]:
    """带 kind 列的合并文件：kind=tree/outage 分别对应两种行。

    固定列位：tree 行为 kind,node,parent,households；
    outage 行为 kind,outage_id,node,start_min,end_min。
    """
    rows = _read_rows(text)
    if not rows:
        raise DataError("合并文件为空")
    header = rows[0]
    if _canon_header(header[0]) != "kind":
        raise DataError("合并文件第一列表头应为 kind（或：类型）")
    tree_nodes: List[dict] = []
    outages: List[dict] = []
    seen_tree: set = set()
    seen_outage: set = set()
    for line_no, row in enumerate(rows[1:], start=2):
        kind = row[0].strip().lower() if row else ""
        if not kind:
            continue
        if kind == "tree":
            cells = list(row[1:]) + [""] * 3
            node = cells[0].strip()
            parent = cells[1].strip() or None
            if not node:
                raise DataError(f"第 {line_no} 行节点名为空")
            if node == parent:
                raise DataError(f"第 {line_no} 行节点 {node} 的父节点不能是自身")
            if node in seen_tree:
                raise DataError(f"第 {line_no} 行节点重复：{node}")
            seen_tree.add(node)
            tree_nodes.append({
                "node": node,
                "parent": parent,
                "households": parse_households(cells[2], node),
            })
        elif kind in {"outage", "outages"}:
            cells = list(row[1:]) + [""] * 4
            outage_id = cells[0].strip()
            node = cells[1].strip()
            start = parse_minute(cells[2], f"第 {line_no} 行起分钟")
            end = parse_minute(cells[3], f"第 {line_no} 行止分钟")
            if not outage_id or not node:
                raise DataError(f"第 {line_no} 行单号或节点为空")
            if end <= start:
                raise DataError(f"第 {line_no} 行止分钟必须大于起分钟")
            if outage_id in seen_outage:
                raise DataError(f"第 {line_no} 行单号重复：{outage_id}")
            seen_outage.add(outage_id)
            outages.append({
                "outage_id": outage_id,
                "node": node,
                "start_min": start,
                "end_min": end,
            })
        else:
            raise DataError(f"第 {line_no} 行 kind 应为 tree/outage，实际为 {kind!r}")

    if not tree_nodes:
        raise DataError("合并文件缺少 kind=tree 的馈线树行")
    if not outages:
        raise DataError("合并文件缺少 kind=outage 的停运单行")
    tree = ParsedTree(nodes=tree_nodes)
    outage_list = ParsedOutages(outages=outages)
    # 结构校验在写入前统一进行；这里只校验单内字段完整性。
    for i, n in enumerate(tree_nodes, start=1):
        if n["parent"] is not None and n["parent"] not in seen_tree:
            raise DataError(f"馈线树节点 {n['node']} 的父节点 {n['parent']} 不存在")
    return tree, outage_list


def detect_kind(text: str) -> str:
    rows = _read_rows(text)
    if not rows:
        raise DataError("文件为空")
    header = rows[0]
    first = _canon_header(header[0]) if header else None
    canon = [_canon_header(cell) for cell in header]
    if first == "kind":
        return "combined"
    if canon[:3] == ["node", "parent", "households"]:
        return "tree"
    if canon[:4] == ["outage_id", "node", "start_min", "end_min"]:
        return "outage"
    raise DataError(f"无法识别的表头：{header!r}")


def tree_from_nodes(nodes: Sequence[dict]) -> Tree:
    return Tree(
        parent={n["node"]: n["parent"] for n in nodes},
        households={n["node"]: int(n["households"]) for n in nodes},
    )


def outages_from_rows(rows: Iterable[dict]) -> List[Outage]:
    return [
        Outage(row["outage_id"], row["node"], int(row["start_min"]), int(row["end_min"]))
        for row in rows
    ]
