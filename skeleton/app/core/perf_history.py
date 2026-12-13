"""独立本地记录事务，与上报队列和业务库隔离。仅存最后四份抽样诊断。"""

import asyncio
import json
import sqlite3
from contextlib import closing, suppress
from pathlib import Path
from typing import Any, cast

from app.core.performance import Recorder

MAX_BYTES = 131072


def persist(path: Path, sample: dict[str, Any]) -> None:
    body = json.dumps(sample, allow_nan=False, separators=(",", ":")).encode()
    if sample.get("schema") != 1 or len(body) > MAX_BYTES:
        raise ValueError("诊断快照超出范围")
    path.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(path, timeout=0.05)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS perf_history_v1(id INTEGER PRIMARY KEY, body BLOB NOT NULL)"
        )
        db.execute("INSERT INTO perf_history_v1(body) VALUES(?)", (body,))
        db.execute(
            "DELETE FROM perf_history_v1 WHERE id <= (SELECT MAX(id)-4 FROM perf_history_v1)"
        )


def recent(path: Path) -> list[dict[str, Any]]:
    """只读打开，不创建缺失的数据库。返回顺序为最近提交在前。"""
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)
    ) as db:
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_BYTES + 1024)
        rows: list[dict[str, Any]] = []
        for (body,) in db.execute("SELECT body FROM perf_history_v1 ORDER BY id DESC LIMIT 4"):
            raw: object = json.loads(body)
            if not isinstance(raw, dict):
                raise ValueError("无效快照")
            item = cast(dict[str, Any], raw)
            if item.get("schema") != 1 or not isinstance(item.get("details"), list):
                raise ValueError("快照无法解析")
            rows.append(item)
        return rows


class LocalHistory:
    """只允许一个后台写任务。业务线程不等待文件锁，不为每个事件分配任务。"""

    def __init__(self, recorder: Recorder, path: Path, interval: float = 2.0):
        self.recorder = recorder
        self.path = path
        self.interval = interval
        self.stopping = asyncio.Event()
        self.written = 0
        self.worker: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self.worker is None:
            self.worker = asyncio.create_task(self._run())

    def _save(self) -> None:
        r = self.recorder
        with r.lock:
            if r.stats["total"] == self.written or r.mode == "limited":
                return
        snap = r.snapshot()
        persist(self.path, snap)
        self.written = snap["total"]

    async def _run(self) -> None:
        delay = self.interval
        while True:
            with suppress(TimeoutError):
                await asyncio.wait_for(self.stopping.wait(), delay)
            final = self.stopping.is_set()
            try:
                await asyncio.to_thread(self._save)
                delay = self.interval
            except (ValueError, TypeError, OSError, sqlite3.Error, OverflowError):
                with self.recorder.lock:
                    self.recorder.stats["historyFailures"] += 1
                delay = min(delay * 2, 30.0)
            if final:
                return

    async def close(self) -> bool:
        """最多等待 500 ms。超时保留实际写入者，绝不报告未落盘的数据已提交。"""
        self.stopping.set()
        if self.worker is not None:
            try:
                await asyncio.wait_for(asyncio.shield(self.worker), 0.5)
            except TimeoutError:
                with self.recorder.lock:
                    self.recorder.stats["historyTimeouts"] += 1
                return False
        with self.recorder.lock:
            return self.written == self.recorder.stats["total"]
