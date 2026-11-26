"""借箱预约的“同时可兑现”可行性求解。

问题：每个未签票的有效预约需要 qty 只箱，且必须**整体**取自其允许站点
集合中的某一个站；每个站有当前可自由动用的 AVAILABLE 箱容量。判断是否
存在一种站点分配，使所有预约同时一次取齐、且箱不重复使用。

这是带资格约束的整体装箱/指派可行性（一般意义上的 NP-hard），业务规模
（少量站点、有限预约）下用带记忆化与约束排序的 DFS 精确求解。这里不产生
任何持久化的“临时分配”，因此普通发运选箱时只会重新求存在性，不会把某次
临时求解用到的箱号当成预约已锁定的箱而误拒。
"""
from __future__ import annotations

from typing import Iterable, Sequence


class Demand:
    __slots__ = ("key", "qty", "allowed")

    def __init__(self, key: str, qty: int, allowed: Sequence[int]):
        self.key = key
        self.qty = qty
        # 允许取箱的站点下标，去重并排序使记忆状态稳定
        self.allowed = tuple(sorted(set(allowed)))


def can_fulfill(demands: Sequence[Demand], supply: Sequence[int]) -> bool:
    """所有 demand 能否在 supply 容量下同时整体满足。"""
    caps0 = tuple(max(0, int(c)) for c in supply)

    # 显然的总量剪枝：每个需求至少占用 qty
    if sum(d.qty for d in demands) > sum(caps0):
        return False
    for d in demands:
        if d.qty <= 0 or not d.allowed:
            return False
        if all(caps0[i] < d.qty for i in d.allowed):
            return False

    # 约束最强（可选站少、量大）的需求先分配
    order = sorted(
        range(len(demands)),
        key=lambda i: (len(demands[i].allowed), -demands[i].qty),
    )
    n = len(order)
    failed: set[tuple[int, tuple[int, ...]]] = set()

    def dfs(pos: int, caps: tuple[int, ...]) -> bool:
        if pos == n:
            return True
        state = (pos, caps)
        if state in failed:
            return False

        # 剪枝 1：剩余需求总量不能超过它们可能用到的站点容量之和
        remaining_qty = 0
        union_stations: set[int] = set()
        for j in range(pos, n):
            dj = demands[order[j]]
            remaining_qty += dj.qty
            union_stations.update(dj.allowed)
        if remaining_qty > sum(caps[i] for i in union_stations):
            failed.add(state)
            return False

        d = demands[order[pos]]
        for si in d.allowed:
            if caps[si] >= d.qty:
                nxt = list(caps)
                nxt[si] -= d.qty
                if dfs(pos + 1, tuple(nxt)):
                    return True
        failed.add(state)
        return False

    return dfs(0, caps0)


def max_removable(
    demands: Sequence[Demand], supply: Sequence[int], station_idx: int
) -> int:
    """在保证所有预约仍可兑现的前提下，能从 station_idx 最多移出多少只箱。

    可行性关于该站容量单调：容量越大越可行，因此可二分最大移出量。
    移出 k 只等价于该站 supply 减少 k（同站 AVAILABLE 箱对容量无差异）。
    """
    total = int(supply[station_idx])
    if total <= 0:
        return 0

    def feasible(k: int) -> bool:
        caps = list(supply)
        caps[station_idx] = total - k
        return can_fulfill(demands, caps)

    if feasible(total):
        return total
    lo, hi = 0, total
    # 不变量：feasible(lo) 为真（k=0 即当前状态，业务上必然可行）
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if feasible(mid):
            lo = mid
        else:
            hi = mid - 1
    return lo


def assignment_example(
    demands: Sequence[Demand], supply: Sequence[int]
) -> dict[str, int] | None:
    """返回一个可行的 {demand.key: station_idx} 分配示例，主要用于诊断。

    不可行时返回 None。
    """
    caps0 = tuple(max(0, int(c)) for c in supply)
    order = sorted(
        range(len(demands)),
        key=lambda i: (len(demands[i].allowed), -demands[i].qty),
    )
    assign: dict[str, int] = {}

    def dfs(pos: int, caps: tuple[int, ...]) -> bool:
        if pos == len(order):
            return True
        d = demands[order[pos]]
        for si in d.allowed:
            if caps[si] >= d.qty:
                nxt = list(caps)
                nxt[si] -= d.qty
                assign[d.key] = si
                if dfs(pos + 1, tuple(nxt)):
                    return True
        return False

    if dfs(0, caps0):
        return assign
    return None
