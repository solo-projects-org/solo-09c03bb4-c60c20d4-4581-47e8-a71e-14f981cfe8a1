"""整数分钟区间的集合运算。

约定：每个区间为半开区间 [start, end)，单位为整数分钟（UTC）。
所有核算均以“分钟”为最小粒度，不做浮点秒运算。
"""

from __future__ import annotations

from typing import Iterable, List, Sequence, Tuple

Interval = Tuple[int, int]


def normalize(intervals: Iterable[Interval]) -> List[Interval]:
    """把任意区间列表合并为互不相交、升序的半开区间列表。

    忽略长度 <= 0 的区间；相邻或重叠的区间会被合并。
    """
    cleaned: List[Interval] = []
    for start, end in intervals:
        start = int(start)
        end = int(end)
        if end <= start:
            continue
        cleaned.append((start, end))
    if not cleaned:
        return []
    cleaned.sort()
    merged: List[Interval] = [cleaned[0]]
    for start, end in cleaned[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:  # 重叠或首尾相接
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def intersect(a: Iterable[Interval], b: Iterable[Interval]) -> List[Interval]:
    """求两个区间集合的交集（结果已规范化）。"""
    left = normalize(a)
    right = normalize(b)
    result: List[Interval] = []
    i = j = 0
    while i < len(left) and j < len(right):
        a_start, a_end = left[i]
        b_start, b_end = right[j]
        start = max(a_start, b_start)
        end = min(a_end, b_end)
        if end > start:
            result.append((start, end))
        if a_end < b_end:
            i += 1
        else:
            j += 1
    return result


def subtract(a: Iterable[Interval], b: Iterable[Interval]) -> List[Interval]:
    """返回 a 中不属于 b 的部分（结果已规范化）。"""
    left = normalize(a)
    right = normalize(b)
    result: List[Interval] = []
    j = 0
    for a_start, a_end in left:
        cursor = a_start
        while j < len(right) and right[j][1] <= a_start:
            j += 1
        k = j
        while k < len(right) and right[k][0] < a_end:
            b_start, b_end = right[k]
            if b_start > cursor:
                result.append((cursor, min(b_start, a_end)))
            cursor = max(cursor, b_end)
            if cursor >= a_end:
                break
            k += 1
        if cursor < a_end:
            result.append((cursor, a_end))
    return result


def overlaps(a: Iterable[Interval], b: Iterable[Interval]) -> bool:
    """两个区间集合是否存在正长度交集。"""
    return bool(intersect(a, b))


def union(interval_sets: Iterable[Iterable[Interval]]) -> List[Interval]:
    """多个区间集合的并集。"""
    combined: List[Interval] = []
    for item in interval_sets:
        combined.extend(item)
    return normalize(combined)


def total_length(intervals: Iterable[Interval]) -> int:
    """区间集合的总长度（分钟）。"""
    return sum(end - start for start, end in normalize(intervals))


def clip(intervals: Iterable[Interval], window: Sequence[Interval]) -> List[Interval]:
    """把区间集合裁剪到窗口内。"""
    return intersect(intervals, window)


def filter_within(intervals: Iterable[Interval], window: Interval) -> List[Interval]:
    """只保留完全落在 window 内的区间段。"""
    return intersect(intervals, [window])
