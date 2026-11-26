"""备份端与接收端共用的底层工具：原子 JSON 持久化与业务异常。

所有状态都落在本地目录，进程重启后从磁盘重建；合成卷与回执同样写本地。
"""

from __future__ import annotations

import json
import os
from pathlib import Path


class BackupError(Exception):
    """可预期的业务拒绝，携带稳定的原因码与可读说明。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def dump_json(path: Path, value) -> None:
    """先写临时文件再原子替换，保证重启不会读到半份状态。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def load_json(path: Path, default):
    if not path.exists():
        return default
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def content_key(off: int, v: int) -> str:
    """接收端内容仓的块身份：偏移 + 切点读到的卷写入序号。"""

    return f"{off:010d}:{v:010d}"


def same_content(a, b) -> bool:
    """text 为字符串，None 表示清零（零块）。"""

    if a is None or b is None:
        return a is None and b is None
    return a == b
