"""端到端语义测试：直接驱动备份端/接收端对象，覆盖题目全部关键约定。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backup.common import BackupError
from backup.driver import Driver
from backup.journal import ChangeJournal


def msg(kind: str, **record) -> dict:
    return {"at": 0, "kind": kind, "record": record}


class ScenarioTraceTests(unittest.TestCase):
    """对仓库自带两个演练记录的完整痕迹断言。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _run(self, name: str) -> Driver:
        import sys

        sys.path.insert(0, str(Path(__file__).parent.parent))
        from scenario_reader import iter_messages

        path = Path(__file__).parent.parent / "examples" / f"{name}.jsonl"
        messages = list(iter_messages(path, {
            "volume", "write", "point", "send", "seal",
            "adopt", "abort", "restore", "restart", "inspect",
        }))
        driver = Driver(Path(self.tmp.name) / name)
        summary = driver.run(messages)
        self.assertEqual(summary["denied"], 0)
        return driver

    def test_late_sibling_keeps_prefix_and_old_versions_stay_valid(self):
        driver = self._run("late-sibling-and-post-cut-clear")
        # p2 先确认成为前缀；后来的 p1 虽也可恢复，也不能让前缀回退。
        detail = [e for e in driver.events if e["kind"] == "adopt"][-1]["detail"]
        self.assertEqual(detail["head"], "p2")
        self.assertFalse(detail["advanced"])
        self.assertEqual(detail["reason"], "sibling-fork-keeps-prefix")
        # p2 切点时块0已清零；恢复必须是 [null, null]，不能取后来的 "later"。
        sidecar = driver.events[-2]["detail"]
        self.assertEqual(sidecar["logical_blocks"], [None, None])
        self.assertEqual(sidecar["total_bytes"], 2)
        # p1 仍可恢复且导出切点时刻的 "x"（块0在 p1 切点后被清零）。
        self.assertEqual(driver._receiver("east").export_volume("p1"), ["x", None])
        self.assertEqual(driver._receiver("east").export_volume("p0"), ["base", None])
        # 巡检：p2 是可靠头，p1 是可恢复分叉，依据链完整。
        report = driver.events[-1]["detail"]
        self.assertEqual(report["reliable_head"], "p2")
        self.assertEqual([b["point"] for b in report["basis_chain"]], ["p0", "p2"])
        self.assertTrue(report["points"]["p1"]["remote"]["status"] == "recoverable")
        self.assertFalse(report["points"]["p1"]["head"])

    def test_journal_gap_forces_full_baseline_and_new_receiver(self):
        driver = self._run("journal-gap-and-new-receiver")
        seals = {e["detail"]["point"]: e["detail"]
                 for e in driver.events if e["kind"] == "seal"}
        # 追踪容量 2 被压过：增量点拿不出继承证明。
        self.assertIn("tracking-gap", seals["inc-at-old"]["reasons"])
        self.assertIn("tracking-gap", seals["inc"]["reasons"])
        # 新接收端没有父点，即便没有缺口也不能声明恢复。
        self.assertIn("parent-not-recoverable", seals["inc"]["reasons"])
        # 全量基线在新接收端成立，并导出切点视图而非当前卷之外的值。
        self.assertTrue(seals["whole"]["recoverable"])
        sidecar = driver.events[-1]["detail"]
        self.assertEqual(sidecar["logical_blocks"], ["hidden", "b"])
        self.assertEqual(sidecar["total_bytes"], 12)
        # old 库前缀保持 p0；new 库最新可靠点为 whole。
        self.assertEqual(driver.sender._receiver_head("old"), "p0")
        self.assertEqual(driver.sender._receiver_head("new"), "whole")


class ChangeJournalTests(unittest.TestCase):
    def test_gap_detection_does_not_treat_unlisted_blocks_as_inherited(self):
        journal = ChangeJournal(2)
        journal.add(1, 0)
        journal.add(2, 1)
        changed, gap = journal.covers(size=4, since_v=0)
        self.assertEqual(changed, {0, 1})
        self.assertFalse(gap)
        # 第三次写入挤出 v1 事件：v1 之后的历史已无证据。
        journal.add(3, 1)
        changed, gap = journal.covers(size=4, since_v=0)
        self.assertEqual(changed, {1})
        self.assertTrue(gap)

    def test_equal_parent_version_is_not_a_change(self):
        journal = ChangeJournal(3)
        journal.add(1, 0)
        journal.add(2, 1)
        changed, gap = journal.covers(size=3, since_v=2)
        self.assertEqual(changed, set())
        self.assertFalse(gap)


class BackupSemanticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.driver = Driver(Path(self.tmp.name) / "case")
        self.d = self.driver
        self.d.handle(0, "volume", {"name": "v", "size": 3, "track": 3})

    def handle(self, kind, **record):
        return self.d.handle(0, kind, record)

    def assert_denied(self, result, code):
        self.assertFalse(result["ok"])
        self.assertEqual(result["detail"]["error"], code)

    def _full_point(self, pid="base"):
        self.handle("point", id=pid, volume="v", parent=None)
        for off in range(3):
            block = self.d.sender.state["points"][pid]["entries"][off]
            self.handle("send", id=pid, off=off, text=block["text"], v=block["v"], receiver="r")
        self.handle("seal", id=pid, receiver="r")
        self.handle("adopt", id=pid, receiver="r")

    def test_stale_current_value_cannot_replace_cut_version(self):
        self.handle("write", volume="v", off=0, text="a")
        self.handle("point", id="p", volume="v", parent=None)
        # 切点后块0改成新值，发送旧点必须带切点版本，拒绝当前新值冒充。
        self.handle("write", volume="v", off=0, text="a2")
        self.assert_denied(
            self.handle("send", id="p", off=0, text="a2", v=2, receiver="r"),
            "version-mismatch",
        )
        self.assert_denied(
            self.handle("send", id="p", off=0, text="a2", v=1, receiver="r"),
            "content-mismatch",
        )
        # 用切点固定的旧版本发送仍然有效，且与当前块内容仓互不覆盖。
        self.handle("send", id="p", off=0, text="a", v=1, receiver="r")

    def test_block_identity_is_immutable_on_receiver(self):
        self.handle("write", volume="v", off=1, text="x")
        self.handle("point", id="p", volume="v", parent=None)
        self.handle("send", id="p", off=1, text="x", v=1, receiver="r")
        with self.assertRaisesRegex(BackupError, "block-conflict|块版本不可变"):
            self.d._receiver("r").receive_block("other", 1, 1, "forged", "r")

    def test_missing_blocks_query_and_resend_original_versions(self):
        self.handle("write", volume="v", off=0, text="a")
        self.handle("write", volume="v", off=1, text="b")
        self._full_point("base")
        self.handle("write", volume="v", off=2, text="c")
        self.handle("point", id="inc", volume="v", parent="base")
        # 尚未发送任何块就 seal：回执列出可补送的缺失块及其原始版本。
        receipt = self.handle("seal", id="inc", receiver="r")["detail"]
        self.assertFalse(receipt["recoverable"])
        self.assertEqual(receipt["missing_blocks"], [{"off": 2, "v": 3, "null": False}])
        # 按原点版本补送后再 seal 即成立；当前卷又变化也不能取新值。
        self.handle("write", volume="v", off=2, text="c2")
        self.handle("send", id="inc", off=2, text="c", v=3, receiver="r")
        again = self.handle("seal", id="inc", receiver="r")["detail"]
        self.assertTrue(again["recoverable"])
        self.assertEqual(self.d._receiver("r").export_volume("inc"), ["a", "b", "c"])

    def test_retry_and_out_of_order_are_idempotent(self):
        self.handle("write", volume="v", off=0, text="a")
        self.handle("point", id="base", volume="v", parent=None)
        block = self.d.sender.state["points"]["base"]["entries"][0]
        first = self.handle("send", id="base", off=0, text="a", v=block["v"], receiver="r")
        second = self.handle("send", id="base", off=0, text="a", v=block["v"], receiver="r")
        self.assertFalse(first["detail"]["duplicated"])
        self.assertTrue(second["detail"]["duplicated"])
        # 补齐其余块后 seal；重复 seal 是幂等的，结论不翻转。
        for off in (1, 2):
            e = self.d.sender.state["points"]["base"]["entries"][off]
            self.handle("send", id="base", off=off, text=None, v=0, receiver="r")
        seal = self.handle("seal", id="base", receiver="r")["detail"]
        self.assertTrue(seal["recoverable"])
        again = self.handle("seal", id="base", receiver="r")["detail"]
        self.assertTrue(again["recoverable"])

    def test_orphan_abort_frees_only_unreferenced_material(self):
        self.handle("write", volume="v", off=0, text="a")
        self._full_point("base")
        self.handle("write", volume="v", off=1, text="b")
        self.handle("write", volume="v", off=2, text="c")
        # 两个同父候选：c1 只要块1；c2 要块1与块2，但块2始终不发送。
        self.handle("point", id="c1", volume="v", parent="base")
        self.handle("point", id="c2", volume="v", parent="base")
        self.handle("send", id="c1", off=1, text="b", v=2, receiver="r")
        self.handle("send", id="c2", off=1, text="b", v=2, receiver="r")
        # c1 资料齐全但值班员在确认前放弃；c2 因缺块2始终 incomplete。
        self.assertFalse(
            self.handle("seal", id="c2", receiver="r")["detail"]["recoverable"]
        )
        receiver = self.d._receiver("r")
        keys_before = set(receiver.state["blocks"])
        result = self.handle("abort", id="c1", receiver="r")["detail"]
        # c1 与 c2 共用块1，不能回收；base 已可恢复更不能动。
        self.assertEqual(result["receiver_cleanup"]["freed"], [])
        self.assertEqual(set(receiver.state["blocks"]), keys_before)
        # 已放弃的点不能再继续传输。
        self.assert_denied(
            self.handle("send", id="c1", off=1, text="b", v=2, receiver="r"),
            "point-aborted",
        )
        self.handle("abort", id="c2", receiver="r")
        # c2 是块1的最后引用者（块2从未到库），放弃后块1才被回收；base 仍在。
        from backup.common import content_key

        self.assertNotIn(content_key(1, 2), receiver.state["blocks"])
        self.assertIn(content_key(0, 1), receiver.state["blocks"])
        # 已承诺可恢复的点拒绝被 abort 抹掉，仍可导出定长原盘。
        self.handle("abort", id="base", receiver="r")
        self.assertTrue(receiver.is_recoverable("base"))
        self.assertEqual(receiver.export_volume("base"), ["a", None, None])

    def test_restart_rebuilds_state_from_disk(self):
        self.handle("write", volume="v", off=0, text="a")
        self._full_point("base")
        self.handle("write", volume="v", off=0, text="a2")
        self.handle("point", id="inc", volume="v", parent="base")
        self.handle("restart", side="sender")
        self.handle("restart", side="receiver", receiver="r")
        entry = self.d.sender.state["points"]["inc"]["entries"][0]
        self.handle("send", id="inc", off=0, text="a2", v=entry["v"], receiver="r")
        seal = self.handle("seal", id="inc", receiver="r")["detail"]
        self.assertTrue(seal["recoverable"])
        self.handle("adopt", id="inc", receiver="r")
        self.assertEqual(self.d.sender._receiver_head("r"), "inc")

    def test_replacement_receiver_starts_without_history(self):
        self.handle("write", volume="v", off=0, text="a")
        self._full_point("base")
        self.handle("write", volume="v", off=0, text="a2")
        self.handle("point", id="inc", volume="v", parent="base")
        # 全新接收端：无父点，增量不能成立，必须改走全量。
        entry = self.d.sender.state["points"]["inc"]["entries"][0]
        self.handle("send", id="inc", off=0, text="a2", v=entry["v"], receiver="fresh")
        seal = self.handle("seal", id="inc", receiver="fresh")["detail"]
        self.assertFalse(seal["recoverable"])
        self.assertIn("parent-not-recoverable", seal["reasons"])
        # inspect 能区分值班结论：无可靠头，该点卡在父点不可恢复。
        report = self.handle("inspect", receiver="fresh")["detail"]
        self.assertIsNone(report["reliable_head"])
        self.assertIn("parent-not-recoverable", report["points"]["inc"]["category"])

    def test_clear_zero_is_a_tracked_versioned_change(self):
        self.handle("write", volume="v", off=0, text="a")
        self.handle("write", volume="v", off=0, text=None)
        self.handle("point", id="p", volume="v", parent=None)
        entry = self.d.sender.state["points"]["p"]["entries"][0]
        self.assertTrue(entry["null"])
        self.assertEqual(entry["v"], 2)
        self.handle("send", id="p", off=0, text=None, v=2, receiver="r")
        for off in (1, 2):
            e = self.d.sender.state["points"]["p"]["entries"][off]
            self.handle("send", id="p", off=off, text=None, v=0, receiver="r")
        seal = self.handle("seal", id="p", receiver="r")["detail"]
        self.assertTrue(seal["recoverable"])
        self.assertEqual(self.d._receiver("r").export_volume("p"), [None, None, None])

    def test_incremental_inherits_untracked_blocks_only_with_evidence(self):
        self.handle("write", volume="v", off=0, text="a")
        self._full_point("base")
        self.handle("write", volume="v", off=1, text="b")
        self.handle("point", id="inc", volume="v", parent="base")
        # 无缺口：未列出的块0属于父点继承，不允许当作本点块发送。
        self.assert_denied(
            self.handle("send", id="inc", off=0, text="a", v=1, receiver="r"),
            "block-not-required",
        )
        entry = self.d.sender.state["points"]["inc"]["entries"][0]
        self.assertEqual(entry["off"], 1)
        self.handle("send", id="inc", off=1, text="b", v=2, receiver="r")
        seal = self.handle("seal", id="inc", receiver="r")["detail"]
        self.assertTrue(seal["recoverable"])
        # 恢复时块0沿父链解析。
        self.assertEqual(self.d._receiver("r").export_volume("inc"), ["a", "b", None])

    def test_full_baseline_after_journal_gap_carries_every_block(self):
        self.handle("write", volume="v", off=0, text="a")
        self._full_point("base")
        # 追踪容量 3：连续 4 次写入，最早事件被挤出，增量证据出现缺口。
        for off, text in ((0, "a1"), (1, "b1"), (1, "b2"), (2, "c1")):
            self.handle("write", volume="v", off=off, text=text)
        self.handle("point", id="broken", volume="v", parent="base")
        broken = self.d.sender.state["points"]["broken"]
        self.assertTrue(broken["needs_full_baseline"])
        # 缺口下清单必须覆盖全部块，而不是只列日志里还能看到的偏移。
        self.assertEqual(
            sorted(e["off"] for e in broken["entries"]), [0, 1, 2]
        )
        seal = self.handle("seal", id="broken", receiver="r")["detail"]
        self.assertIn("tracking-gap", seal["reasons"])
        # 值班员改请求全量切点：新点自带完整基线，可在同一库独立成立。
        self.handle("point", id="whole", volume="v", parent=None)
        for entry in self.d.sender.state["points"]["whole"]["entries"]:
            self.handle(
                "send", id="whole", off=entry["off"],
                text=entry["text"], v=entry["v"], receiver="r2",
            )
        seal2 = self.handle("seal", id="whole", receiver="r2")["detail"]
        self.assertTrue(seal2["recoverable"])
        self.assertEqual(
            self.d._receiver("r2").export_volume("whole"), ["a1", "b2", "c1"]
        )


if __name__ == "__main__":
    unittest.main()
