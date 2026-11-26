"""备份接收端（备份库）。

内容仓按 ``(偏移, 卷写入序号)`` 存放不可变块版本：同一块随后又更新或
清零，已经接收的旧块仍对自己的点有效。点登记独立于内容仓，先到的块
可以先落仓。只有在下列两条都成立时，接收端才给出该点的完整确认：

1. 点清单（证明）要求的必要块内容全部在仓，且内容与证明一致；
2. 父点本身在本接收端可恢复（全量点无父点，自行成立）。

父代缺失时可以先接收资料并登记，但不能声明可恢复。abort 只回收没有
其他登记点使用的块；已承诺可恢复的点始终能导出定长原盘字节。
"""

from __future__ import annotations

from pathlib import Path

from .common import BackupError, content_key, dump_json, load_json, same_content


class BackupReceiver:
    def __init__(self, root: str | Path, name: str):
        self.name = name
        self.root = Path(root) / name
        self.root.mkdir(parents=True, exist_ok=True)
        self.state = load_json(
            self.root / "state.json",
            {
                "name": name,
                # key "off:v" -> {"off", "v", "null", "text"}
                "blocks": {},
                # point_id -> 登记记录
                "points": {},
            },
        )

    def save(self) -> None:
        dump_json(self.root / "state.json", self.state)

    # ------------------------------------------------------------------ 块接收
    def receive_block(
        self, point_id: str, off: int, v: int, text, receiver: str
    ) -> dict:
        """块先入内容仓，允许乱序与重试；同身份块内容冲突则拒绝。"""

        key = content_key(off, v)
        incoming = {
            "off": off,
            "v": v,
            "null": text is None,
            "text": text,
        }
        existing = self.state["blocks"].get(key)
        if existing is not None:
            if not same_content(existing["text"], text):
                raise BackupError(
                    "block-conflict",
                    f"块身份 ({off}, v{v}) 已存在不同内容，块版本不可变",
                )
            duplicated = True
        else:
            self.state["blocks"][key] = incoming
            duplicated = False
        self.save()
        return {
            "receiver": self.name,
            "point": point_id,
            "off": off,
            "v": v,
            "duplicated": duplicated,
            "stored": True,
        }

    # ------------------------------------------------------------------ 切点登记与确认
    def register_point(self, proof: dict) -> None:
        """登记点身份与证明。资料可以先到，登记不代表可恢复。"""

        point_id = proof["id"]
        existing = self.state["points"].get(point_id)
        if existing is not None:
            # 同一身份的证明必须一致，防止重试里夹带被改写的清单。
            if existing["proof"] != proof:
                raise BackupError("proof-conflict", f"点 {point_id} 的证明与已登记版本不一致")
            return
        self.state["points"][point_id] = {
            "id": point_id,
            "parent": proof["parent"],
            "full": proof["full"],
            "size": proof["size"],
            "proof": proof,
            "status": "incomplete",
        }
        self.save()

    def _registered(self, point_id: str) -> dict:
        try:
            return self.state["points"][point_id]
        except KeyError:
            raise BackupError("unknown-point", f"接收端没有点 {point_id} 的登记") from None

    def missing_for(self, point_id: str) -> list[dict]:
        """列出点证明要求、但内容仓缺失或内容不符的块（可据此按原点补送）。"""

        record = self._registered(point_id)
        missing = []
        for entry in record["proof"]["entries"]:
            key = content_key(entry["off"], entry["v"])
            block = self.state["blocks"].get(key)
            if block is None or not same_content(block["text"], entry["text"]):
                missing.append(
                    {"off": entry["off"], "v": entry["v"], "null": entry["null"]}
                )
        return missing

    def seal(self, proof: dict) -> dict:
        """尝试宣告可恢复；条件不齐时给出确切原因，绝不产生虚假确认。"""

        self.register_point(proof)
        point_id = proof["id"]
        record = self.state["points"][point_id]

        receipt = {
            "receiver": self.name,
            "point": point_id,
            "parent": proof["parent"],
            "recoverable": False,
            "reasons": [],
            "missing_blocks": [],
        }
        if proof.get("needs_full_baseline"):
            receipt["reasons"].append("tracking-gap")
        missing = self.missing_for(point_id)
        receipt["missing_blocks"] = missing
        if missing:
            receipt["reasons"].append("missing-blocks")
        if not proof["full"]:
            parent = proof["parent"]
            parent_record = self.state["points"].get(parent)
            if parent_record is None or parent_record["status"] != "recoverable":
                receipt["reasons"].append("parent-not-recoverable")
        if not receipt["reasons"]:
            record["status"] = "recoverable"
            receipt["recoverable"] = True
        else:
            record["status"] = "incomplete"
        self.save()
        return receipt

    def is_recoverable(self, point_id: str) -> bool:
        record = self.state["points"].get(point_id)
        return record is not None and record["status"] == "recoverable"

    # ------------------------------------------------------------------ 放弃与回收
    def abort(self, point_id: str) -> dict:
        """移除候选登记，只回收没有其他登记点引用的块资料。"""

        record = self.state["points"].get(point_id)
        freed = []
        if record is not None and record["status"] != "recoverable":
            # 先在登记仍存在时计算引用集合，再移除本点，
            # 这样仅被本点引用的块才会进入回收候选。
            used = self._referenced_keys()
            del self.state["points"][point_id]
            remaining = self._referenced_keys()
            for entry in record["proof"]["entries"]:
                key = content_key(entry["off"], entry["v"])
                if key in used and key not in remaining and key in self.state["blocks"]:
                    del self.state["blocks"][key]
                    freed.append(key)
        self.save()
        return {"receiver": self.name, "point": point_id, "freed": freed}

    def _referenced_keys(self) -> set[str]:
        used: set[str] = set()
        for record in self.state["points"].values():
            for entry in record["proof"]["entries"]:
                used.add(content_key(entry["off"], entry["v"]))
        return used

    # ------------------------------------------------------------------ 恢复导出
    def _resolve(self, point_id: str, off: int) -> dict:
        """沿父链解析某偏移在该点的确切块版本。"""

        record = self._registered(point_id)
        if record["status"] != "recoverable":
            raise BackupError("not-recoverable", f"点 {point_id} 尚未可恢复，禁止导出")
        for entry in record["proof"]["entries"]:
            if entry["off"] == off:
                block = self.state["blocks"][content_key(off, entry["v"])]
                if not same_content(block["text"], entry["text"]):
                    raise BackupError("corrupt-block", f"点 {point_id} 偏移 {off} 内容与证明不符")
                return block
        if record["full"]:
            raise BackupError("corrupt-manifest", f"全量点 {point_id} 缺少偏移 {off} 的证明")
        return self._resolve(record["parent"], off)

    def export_volume(self, point_id: str) -> list:
        """导出定长原盘：逐偏移解析，长度恒为卷大小，清零块为 null。"""

        record = self._registered(point_id)
        if record["status"] != "recoverable":
            raise BackupError("not-recoverable", f"点 {point_id} 尚未可恢复，禁止导出")
        return [
            self._resolve(point_id, off)["text"] for off in range(record["size"])
        ]

    # ------------------------------------------------------------------ 巡检
    def inspect(self) -> dict:
        points = {}
        for point_id, record in self.state["points"].items():
            points[point_id] = {
                "status": record["status"],
                "parent": record["parent"],
                "full": record["full"],
                "missing_blocks": self.missing_for(point_id)
                if record["status"] != "recoverable"
                else [],
            }
        return {"receiver": self.name, "points": points}
