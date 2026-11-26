"""演练驱动：按 JSONL 到达顺序调度备份端与接收端。

同进程内用方法调用模拟两端通信，两端各自持久化到独立目录；restart 消息
会丢弃内存对象并从磁盘重建，验证断线/重启后状态仍可沿用。所有回执、
巡检报告、合成卷都写在本地输出目录。
"""

from __future__ import annotations

import json
from pathlib import Path

from .common import BackupError
from .receiver import BackupReceiver
from .sender import BackupSender


class Driver:
    def __init__(self, out_dir: str | Path):
        self.out = Path(out_dir)
        (self.out / "receipts").mkdir(parents=True, exist_ok=True)
        (self.out / "restore").mkdir(parents=True, exist_ok=True)
        self.sender = BackupSender(self.out / "sender")
        self.receivers: dict[str, BackupReceiver] = {}
        self.sequence = 0
        self.events: list[dict] = []

    # ------------------------------------------------------------ 生命周期
    def _receiver(self, name: str) -> BackupReceiver:
        if name not in self.receivers:
            self.receivers[name] = BackupReceiver(self.out / "receivers", name)
        return self.receivers[name]

    def restart(self, side: str, receiver: str | None) -> None:
        if side == "sender":
            self.sender = BackupSender(self.out / "sender")
        elif side == "receiver":
            names = [receiver] if receiver else list(self.receivers)
            for name in names:
                self.receivers[name] = BackupReceiver(self.out / "receivers", name)
        else:
            raise BackupError("bad-restart", f"未知重启侧 {side}")

    # ------------------------------------------------------------ 回执落盘
    def _write_receipt(self, kind: str, key: str, payload: dict) -> Path:
        self.sequence += 1
        safe = str(key).replace("/", "_")
        path = self.out / "receipts" / f"{self.sequence:04d}-{kind}-{safe}.json"
        with path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        return path

    def _log(self, at: int, kind: str, record: dict, ok: bool, detail: dict) -> None:
        event = {"at": at, "kind": kind, "ok": ok, "record": record, "detail": detail}
        self.events.append(event)
        with (self.out / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")

    # ------------------------------------------------------------ 主分发
    def handle(self, at: int, kind: str, record: dict) -> dict:
        handler = getattr(self, f"_on_{kind}", None)
        if handler is None:
            raise BackupError("unknown-kind", f"未实现的消息 {kind}")
        try:
            detail = handler(record)
            ok = True
        except BackupError as error:
            detail = {"error": error.code, "message": error.message}
            ok = False
        self._log(at, kind, record, ok, detail)
        return {"ok": ok, "detail": detail}

    # ------------------------------------------------------------ 各消息
    def _on_volume(self, record: dict) -> dict:
        self.sender.declare_volume(
            record["name"], int(record["size"]), int(record["track"])
        )
        return {"volume": record["name"], "size": record["size"], "track": record["track"]}

    def _on_write(self, record: dict) -> dict:
        self.sender.write(record["volume"], int(record["off"]), record.get("text"))
        return {"volume": record["volume"], "off": record["off"]}

    def _on_point(self, record: dict) -> dict:
        self.sender.cut_point(record["id"], record["volume"], record.get("parent"))
        point = self.sender.state["points"][record["id"]]
        return {
            "point": record["id"],
            "parent": point["parent"],
            "full": point["full"],
            "needs_full_baseline": point["needs_full_baseline"],
            "required_offsets": [e["off"] for e in point["entries"]],
        }

    def _on_send(self, record: dict) -> dict:
        envelope = self.sender.prepare_send(
            record["id"],
            int(record["off"]),
            record.get("text"),
            int(record["v"]),
            record["receiver"],
        )
        ack = self._receiver(record["receiver"]).receive_block(
            record["id"], envelope["off"], envelope["v"], envelope["text"],
            record["receiver"],
        )
        self.sender.record_send(record["id"], record["receiver"], envelope["off"], envelope["v"])
        self._write_receipt("send", record["id"], {"ok": True, **record, "ack": ack})
        return ack

    def _proof(self, point_id: str) -> dict:
        point = self.sender.state["points"][point_id]
        return {
            "id": point["id"],
            "volume": point["volume"],
            "size": point["size"],
            "parent": point["parent"],
            "full": point["full"],
            "needs_full_baseline": point["needs_full_baseline"],
            "entries": point["entries"],
        }

    def _on_seal(self, record: dict) -> dict:
        point_id = record["id"]
        if point_id not in self.sender.state["points"]:
            raise BackupError("unknown-point", f"备份端没有点 {point_id}，无法提供证明")
        receipt = self._receiver(record["receiver"]).seal(self._proof(point_id))
        self._write_receipt("seal", point_id, receipt)
        return receipt

    def _on_adopt(self, record: dict) -> dict:
        receiver = self._receiver(record["receiver"])
        status = (
            "recoverable"
            if receiver.is_recoverable(record["id"])
            else "not-recoverable"
        )
        result = self.sender.adopt(record["id"], record["receiver"], status)
        self._write_receipt("adopt", record["id"], result)
        return result

    def _on_abort(self, record: dict) -> dict:
        point_id = record["id"]
        receiver_name = record.get("receiver")
        result = self.sender.abort(point_id, receiver_name)
        if receiver_name is not None:
            # 接收端可能只有先到的块而未登记点，abort 也要能回收这些资料。
            result["receiver_cleanup"] = self._receiver(receiver_name).abort(point_id)
        self._write_receipt("abort", point_id, result)
        return result

    def _on_restore(self, record: dict) -> dict:
        receiver = self._receiver(record["receiver"])
        blocks = receiver.export_volume(record["id"])
        base = self.out / "restore" / f"{record['id']}"
        encoded, width, nulls = self._encode(blocks)
        bin_path = base.with_suffix(".bin")
        bin_path.write_bytes(encoded)
        sidecar = {
            "point": record["id"],
            "receiver": record["receiver"],
            "volume_size": len(blocks),
            "slot_bytes": width,
            "total_bytes": len(encoded),
            "null_offsets": nulls,
            "logical_blocks": blocks,
            "raw_file": bin_path.name,
        }
        with base.with_suffix(".json").open("w", encoding="utf-8") as handle:
            json.dump(sidecar, handle, ensure_ascii=False, indent=2, sort_keys=True)
        return sidecar

    @staticmethod
    def _encode(blocks: list) -> tuple[bytes, int, list[int]]:
        """把逻辑文字块编成定长槽位的原盘字节：清零块写全 0 槽。"""

        payloads = [b"" if text is None else text.encode("utf-8") for text in blocks]
        width = max([1] + [len(p) for p in payloads])
        nulls = [off for off, text in enumerate(blocks) if text is None]
        raw = b"".join(
            (b"\x00" * width) if text is None else payload.ljust(width, b"\x00")
            for text, payload in zip(blocks, payloads)
        )
        return raw, width, nulls

    def _on_restart(self, record: dict) -> dict:
        self.restart(record["side"], record.get("receiver"))
        return {"restarted": record["side"], "receiver": record.get("receiver")}

    def _on_inspect(self, record: dict) -> dict:
        receiver_name = record["receiver"]
        receiver = self._receiver(receiver_name)
        remote = receiver.inspect()
        head = self.sender._receiver_head(receiver_name)
        basis = []
        cur = head
        while cur is not None:
            point = self.sender.state["points"][cur]
            basis.append({"point": cur, "parent": point["parent"], "full": point["full"]})
            cur = point["parent"]
        basis.reverse()

        points = {}
        for point_id, point in self.sender.state["points"].items():
            local = self.sender.point_status_for(point_id, receiver_name)
            remote_state = remote["points"].get(point_id)
            # 已确认可恢复的点优先归类，缺口/缺块只描述未完成状态。
            if remote_state is not None and remote_state["status"] == "recoverable":
                category = "recoverable"
            else:
                category = local["category"]
            if remote_state is not None and remote_state["status"] == "incomplete":
                reasons = []
                if any(
                    e["v"] == b["v"] and e["off"] == b["off"]
                    for e in point["entries"]
                    for b in remote_state["missing_blocks"]
                ):
                    reasons.append("missing-blocks")
                if not point["full"] and not receiver.is_recoverable(point["parent"]):
                    reasons.append("parent-not-recoverable")
                if point["needs_full_baseline"]:
                    reasons.append("tracking-gap")
                if reasons:
                    category = "incomplete:" + "+".join(reasons)
            points[point_id] = {
                "category": category,
                "parent": point["parent"],
                "full": point["full"],
                "needs_full_baseline": point["needs_full_baseline"],
                "remote": remote_state,
                "head": head == point_id,
            }
        report = {
            "receiver": receiver_name,
            "reliable_head": head,
            "basis_chain": basis,
            "points": points,
        }
        self._write_receipt("inspect", receiver_name, report)
        return report

    # ------------------------------------------------------------ 批量运行
    def run(self, messages: list[dict]) -> dict:
        results = []
        for row in messages:
            results.append(self.handle(row["at"], row["kind"], row["record"]))
        summary = {
            "total": len(results),
            "ok": sum(1 for item in results if item["ok"]),
            "denied": sum(1 for item in results if not item["ok"]),
            "heads": {
                name: self.sender._receiver_head(name) for name in self.receivers
            },
        }
        with (self.out / "summary.json").open("w", encoding="utf-8") as handle:
            json.dump(summary, handle, ensure_ascii=False, indent=2, sort_keys=True)
        return summary
