"""本地块级备份端（发送端）。

职责：
- 维护卷的当前块视图与单调卷写入序号，提供写入/清零入口；
- 建立备份切点：每个点有独立身份与确切父点，切点瞬间按当时的块版本
  （内容 + 卷写入序号）固定清单，之后卷再变化不影响已建立的点；
- 用容量有限的变化追踪记录识别父子点之间的改动；追踪区出现缺口时，
  增量点被标记为需要完整基线，未列出的块绝不视为从父点继承；
- 为逐块传输固定每个块的出处版本，防止把当前卷的同偏移新值发给旧点；
- 记录各接收端对各点的确认情况，供断线/重启/更换接收端后继续备份。
"""

from __future__ import annotations

from pathlib import Path

from .common import BackupError, dump_json, load_json, same_content
from .journal import ChangeJournal


class BackupSender:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.state = load_json(
            self.root / "meta.json",
            {
                "volumes": {},
                # point_id -> 点记录
                "points": {},
                # receiver -> {point_id -> 接收端确认时的状态码}
                "adoptions": {},
            },
        )

    # ------------------------------------------------------------------ 持久化
    def save(self) -> None:
        dump_json(self.root / "meta.json", self.state)

    # ------------------------------------------------------------------ 卷操作
    def declare_volume(self, name: str, size: int, track: int) -> None:
        if name in self.state["volumes"]:
            raise BackupError("duplicate-volume", f"卷 {name} 已声明")
        if size <= 0 or track <= 0:
            raise BackupError("bad-volume", "卷大小与追踪容量必须为正整数")
        self.state["volumes"][name] = {
            "name": name,
            "size": size,
            "track": track,
            "next_v": 1,
            # off -> {"text": str|None, "v": int}
            "blocks": {},
            "journal": ChangeJournal(track).to_json(),
        }
        self.save()

    def _volume(self, name: str) -> dict:
        try:
            return self.state["volumes"][name]
        except KeyError:
            raise BackupError("unknown-volume", f"未知卷 {name}") from None

    def write(self, volume: str, off: int, text) -> None:
        """写一个逻辑文字块；text 为 None 表示清零。"""

        vol = self._volume(volume)
        if not 0 <= off < vol["size"]:
            raise BackupError("bad-offset", f"偏移 {off} 越界")
        if text is not None and not isinstance(text, str):
            raise BackupError("bad-text", "text 必须为字符串或 null")
        v = vol["next_v"]
        vol["next_v"] += 1
        vol["blocks"][str(off)] = {"text": text, "v": v}
        journal = ChangeJournal.from_json(vol["track"], vol["journal"])
        journal.add(v, off)
        vol["journal"] = journal.to_json()
        self.save()

    # ------------------------------------------------------------------ 切点
    def cut_point(self, point_id: str, volume: str, parent) -> None:
        if point_id in self.state["points"]:
            raise BackupError("duplicate-point", f"点 {point_id} 已存在")
        vol = self._volume(volume)
        if parent is not None and parent not in self.state["points"]:
            raise BackupError("unknown-parent", f"父点 {parent} 不在备份端目录")
        if parent is not None:
            parent_rec = self.state["points"][parent]
            if parent_rec["volume"] != volume:
                raise BackupError("parent-volume-mismatch", "父子点必须属于同一卷")

        journal = ChangeJournal.from_json(vol["track"], vol["journal"])
        full = parent is None
        gap = False
        if not full:
            parent_v = self.state["points"][parent]["cut_v"]
            changed, gap = journal.covers(vol["size"], parent_v)

        entries = []
        for off in range(vol["size"]):
            cur = vol["blocks"].get(str(off), {"text": None, "v": 0})
            if full or gap or off in changed:
                # 完整基线：全部块都要有证据。
                # 增量且无缺口：只列有证据的改动块；其余块合法地从父点继承。
                entries.append(
                    {
                        "off": off,
                        "v": cur["v"],
                        "null": cur["text"] is None,
                        "text": cur["text"],
                    }
                )
        self.state["points"][point_id] = {
            "id": point_id,
            "volume": volume,
            "size": vol["size"],
            "parent": parent,
            "full": full,
            # 追踪区缺口：增量无法证明继承关系，该点只能作为完整基线送达。
            "needs_full_baseline": gap,
            "cut_v": vol["next_v"] - 1,
            "entries": entries,
            "aborted": False,
        }
        self.save()

    def _point(self, point_id: str) -> dict:
        try:
            return self.state["points"][point_id]
        except KeyError:
            raise BackupError("unknown-point", f"未知点 {point_id}") from None

    def _entry(self, point: dict, off: int) -> dict | None:
        for entry in point["entries"]:
            if entry["off"] == off:
                return entry
        return None

    # ------------------------------------------------------------------ 传输
    def prepare_send(self, point_id: str, off: int, text, v: int, receiver: str) -> dict:
        """核对发送块与切点固定版本一致，拒绝拿当前卷新值冒充旧点数据。"""

        point = self._point(point_id)
        if point["aborted"]:
            raise BackupError("point-aborted", f"点 {point_id} 已放弃")
        entry = self._entry(point, off)
        if entry is None:
            # 增量点里未列出的块属于父点继承，不应单独作为本点块发送。
            raise BackupError(
                "block-not-required",
                f"点 {point_id} 的偏移 {off} 由父点继承，不在本点清单内",
            )
        if v != entry["v"]:
            raise BackupError(
                "version-mismatch",
                f"点 {point_id} 偏移 {off} 切点版本为 {entry['v']}，收到 {v}",
            )
        if not same_content(text, entry["text"]):
            raise BackupError("content-mismatch", "发送内容与切点固定的块版本不一致")
        return {
            "point": point_id,
            "off": off,
            "v": v,
            "null": text is None,
            "text": text,
            "receiver": receiver,
        }

    def record_send(self, point_id: str, receiver: str, off: int, v: int) -> None:
        point = self._point(point_id)
        point.setdefault("ledgers", {}).setdefault(receiver, []).append(
            {"off": off, "v": v}
        )
        self.save()

    # ------------------------------------------------------------------ 确认与清理
    def adopt(self, point_id: str, receiver: str, status: str) -> dict:
        point = self._point(point_id)
        self.state["adoptions"].setdefault(receiver, {})[point_id] = status
        result = {
            "receiver": receiver,
            "point": point_id,
            "accepted": False,
            "advanced": False,
            "head": None,
            "reason": None,
        }
        if status != "recoverable":
            result["reason"] = "receiver-not-recoverable"
            self.save()
            return result
        result["accepted"] = True
        head = self._receiver_head(receiver)
        if head is not None and point_id != head and not self._is_ancestor(
            point_id, head
        ):
            # 同父分叉：后来的确认不能让已生效的连续前缀往回退。
            result["head"] = head
            result["reason"] = "sibling-fork-keeps-prefix"
            self.save()
            return result
        if head == point_id:
            result["advanced"] = False
        else:
            result["advanced"] = True
        result["head"] = point_id
        self.save()
        return result

    def _receiver_head(self, receiver: str) -> str | None:
        """该接收端已对外生效的连续前缀末端。"""

        confirmed = self.state["adoptions"].get(receiver, {})
        head = None
        for point_id, status in confirmed.items():
            if status != "recoverable":
                continue
            if head is None:
                head = point_id
                continue
            if self._is_ancestor(head, point_id):
                head = point_id
            # 分叉点之间无祖先关系：保持既有 head，不回退。
        return head

    def _is_ancestor(self, maybe_ancestor: str, point_id: str) -> bool:
        cur = point_id
        while cur is not None:
            if cur == maybe_ancestor:
                return True
            cur = self.state["points"][cur]["parent"]
        return False

    def abort(self, point_id: str, receiver: str | None) -> dict:
        """停止等待候选点；只回收没有其他存活点使用的资料。"""

        point = self._point(point_id)
        point["aborted"] = True
        if receiver is not None:
            self.state["adoptions"].setdefault(receiver, {}).pop(point_id, None)
        self.save()
        return {"point": point_id, "receiver": receiver, "aborted": True}

    # ------------------------------------------------------------------ 状态查询
    def point_status_for(self, point_id: str, receiver: str) -> dict:
        """综合备份端与接收端确认情况，供值班员判断下一步。"""

        point = self._point(point_id)
        confirmed = self.state["adoptions"].get(receiver, {}).get(point_id)
        if confirmed == "recoverable":
            category = "recoverable"
        elif point["needs_full_baseline"]:
            category = "needs-full-baseline"
        elif point["aborted"]:
            category = "aborted"
        else:
            category = "pending-blocks"
        return {
            "point": point_id,
            "parent": point["parent"],
            "full": point["full"],
            "needs_full_baseline": point["needs_full_baseline"],
            "aborted": point["aborted"],
            "receiver": receiver,
            "receiver_status": confirmed,
            "category": category,
        }

    def required_offsets(self, point_id: str) -> list[int]:
        return [entry["off"] for entry in self._point(point_id)["entries"]]
