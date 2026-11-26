"""命令行入口：对一个或多个 JSONL 演练记录运行完整备份演练。

    python3 -m backup.cli examples --out run-data

每个场景得到独立输出目录，内含两端持久化状态、回执、事件流、合成卷
与巡检报告；业务拒绝（如追踪缺口、父点不可恢复）属于正常演练结果，
只有输入格式错误才会以非零码退出。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from scenario_reader import iter_messages

from .common import BackupError
from .driver import Driver

MESSAGE_TYPES = [
    "abort",
    "adopt",
    "inspect",
    "point",
    "restart",
    "restore",
    "seal",
    "send",
    "volume",
    "write",
]


def run_file(path: Path, out_root: Path) -> dict:
    out_dir = out_root / path.stem
    messages = list(iter_messages(path, set(MESSAGE_TYPES)))
    driver = Driver(out_dir)
    summary = driver.run(messages)
    print(f"== {path.name} -> {out_dir}")
    print(
        f"   消息 {summary['total']} 条，成功 {summary['ok']}，"
        f"拒绝 {summary['denied']}，各库可靠前缀 {summary['heads']}"
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="块级增量备份演练")
    parser.add_argument("source", type=Path, help="JSONL 文件或包含 JSONL 的目录")
    parser.add_argument("--out", type=Path, default=Path("run-data"), help="本地输出目录")
    args = parser.parse_args(argv)

    paths = (
        sorted(args.source.glob("*.jsonl"))
        if args.source.is_dir()
        else [args.source]
    )
    if not paths:
        print("没有可运行的 JSONL 场景", file=sys.stderr)
        return 2
    try:
        for path in paths:
            run_file(path, args.out)
    except (ValueError, BackupError) as error:
        print(f"演练失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
