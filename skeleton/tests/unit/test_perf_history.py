"""本地记录故障不连带业务请求。"""

import asyncio
import sqlite3
from pathlib import Path

import pytest

from app.core.perf_history import LocalHistory, persist, recent
from app.core.performance import Recorder


def test_bounded_history_and_rollback(tmp_path: Path) -> None:
    path = tmp_path / "timeline.sqlite3"
    with pytest.raises(sqlite3.Error):
        recent(path)
    assert not path.exists()
    rec = Recorder()
    for _ in range(9):
        rec.end(rec.begin("fixture"), "failed")
        persist(path, rec.snapshot())
    assert [r["total"] for r in recent(path)] == [9, 8, 7, 6]
    with pytest.raises(ValueError):
        persist(path, dict(schema=1, text="x" * 131073))
    assert recent(path)[0]["total"] == 9


def test_history_background_and_recovery(tmp_path: Path) -> None:
    async def exercise() -> None:
        rec = Recorder()
        db = tmp_path / "last.db"
        history = LocalHistory(rec, db, 0.01)
        history.start()
        rec.end(rec.begin("safe"))
        assert await history.close()
        assert recent(db)[0]["total"] == 1
        lock = sqlite3.connect(db)
        try:
            lock.execute("BEGIN EXCLUSIVE")
            run = LocalHistory(rec, db, 0.01)
            run.start()
            rec.end(rec.begin("old"), "failed")
            for _ in range(100):
                await asyncio.sleep(0.01)
                if rec.stats["historyFailures"]:
                    break
            assert rec.stats["historyFailures"]
            assert rec.stats["total"] == 2
            lock.rollback()
            # 分别验证后台恢复和停机，避免仅依赖停机时最后一次抢写。
            for _ in range(100):
                if run.written == 2:
                    break
                await asyncio.sleep(0.01)
            assert run.written == 2
            assert await run.close()
            assert recent(db)[0]["total"] == 2
        finally:
            lock.close()

    asyncio.run(exercise())


def test_close_never_acknowledges_uncommitted_write(tmp_path: Path) -> None:
    async def exercise() -> None:
        rec = Recorder()
        history = LocalHistory(rec, tmp_path / "closed.db")
        rec.end(rec.begin("commit"))
        rec.set_pressure(True)
        history.start()
        assert not await history.close()
        assert not history.path.exists()

    asyncio.run(exercise())
