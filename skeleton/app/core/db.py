from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import PoolProxiedConnection, QueuePool

from app.core.performance import Recorder


class Base(DeclarativeBase):
    """共享 ORM Base。

    领域模型统一继承此 Base，便于 Alembic 自动发现 metadata。
    """


def observed_pool(recorder: Recorder) -> type[QueuePool]:
    """从借用请求到连接可用，包含连接创建和校验。db.held 单独计量。"""

    class ObservedPool(QueuePool):
        def connect(self) -> PoolProxiedConnection:
            span = recorder.begin("db.acquire")
            saturated = self.overflow() >= 0 and self.checkedin() == 0
            try:
                connection = super().connect()
            except Exception:
                recorder.end(span, "failed")
                raise
            recorder.end(span)
            if saturated:
                recorder.end(recorder.begin("db.noIdle"))
            return connection

    return ObservedPool


def read_page[T](recorder: Recorder, query: Callable[[], Sequence[T]]) -> Sequence[T]:
    """仓储显式提供已物化的结果。保留原结果，既不遍历游标也不改写分页。"""
    span = recorder.begin("db.materialize")
    try:
        rows = query()
        length = len(rows)
    except Exception:
        recorder.end(span, "failed")
        raise
    recorder.end(span)
    with recorder.lock:
        recorder.stats["resultRows"] += length
        recorder.stats["maxResultRows"] = max(recorder.stats["maxResultRows"], length)
    return rows


def ordered_ids(result: CursorResult[Any]) -> list[int]:
    """读取单列 ID 投影。保留次序、重复项与完整结果，只限制中间 Row 的存活量。"""
    ids: list[int] = []
    try:
        while batch := result.fetchmany(96):
            ids.extend(row[0] for row in batch)
            del batch
        return ids
    finally:
        result.close()
