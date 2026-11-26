"""容量有限的变化追踪记录。

只保留最近 ``capacity`` 条写入事件（写入或清零都算一条）。当客户的写入
压过最早记录时，被挤出的偏移是否真的相对父点未再变化已无法证明，此时
``covers`` 必须如实报告缺口，由上层重新取得有证据的完整基线，绝不能把
未列出的块当成从父点继承。
"""

from __future__ import annotations


class ChangeJournal:
    def __init__(self, capacity: int):
        if capacity <= 0:
            raise ValueError("变化追踪容量必须为正整数")
        self.capacity = capacity
        # 元素为 (卷写入序号 v, 块偏移 off)，按发生顺序排列。
        self.events: list[tuple[int, int]] = []

    def add(self, v: int, off: int) -> None:
        self.events.append((v, off))
        if len(self.events) > self.capacity:
            del self.events[: len(self.events) - self.capacity]

    def to_json(self) -> list:
        return [[v, off] for v, off in self.events]

    @classmethod
    def from_json(cls, capacity: int, raw: list) -> "ChangeJournal":
        journal = cls(capacity)
        journal.events = [(int(item[0]), int(item[1])) for item in raw]
        return journal

    def covers(self, size: int, since_v: int) -> tuple[set[int], bool]:
        """返回 ``(自 since_v 以来有证据的改动偏移集合, 是否出现缺口)``。

        只保留序号严格大于 ``since_v`` 的事件——序号等于父点切点时的事件
        已被父点自己捕捉。缺口指：仍在窗口内的最早事件之前，可能还有被
        压出窗口的事件，无法证明任何偏移在 ``since_v`` 之后未变。
        """

        retained = [event for event in self.events if event[0] > since_v]
        gap = bool(retained) and retained[0][0] > since_v + 1
        return {off for _, off in retained}, gap
