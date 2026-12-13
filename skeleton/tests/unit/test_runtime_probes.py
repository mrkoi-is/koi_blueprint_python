"""真实 SQLite 队列、同步任务取消和 ASGI 透传。"""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from app.core.db import observed_pool, ordered_ids, read_page
from app.core.job_budget import JobBudget, Overloaded
from app.core.performance import Recorder, current_trace, observe_database
from app.main import create_app
from scripts.paced_load import summarize


def test_http_association_and_retry() -> None:
    app = create_app()
    client = TestClient(app)
    try:
        trace = "a" * 32
        for n in (1, 2):
            h = {"x-koi-trace": trace, "x-koi-parent": "c" * 16, "x-koi-attempt": str(n)}
            assert client.get("/health", headers=h).headers["x-koi-trace"] == trace
        rec: Recorder = app.state.performance
        info = rec.snapshot()
        events = [e for e in info["recent"] if e["action"] == "http.request"]
        assert [e["attempt"] for e in events] == [1, 2]
        assert all(e["parentSpan"] == "c" * 16 and e["id"] == trace for e in events)
        assert events[0]["span"] != events[1]["span"]
        assert current_trace.get() == ""
        assert rec.counts["http.request"]["total"] == 2
    finally:
        client.close()


def test_pool_hold_is_not_acquisition(tmp_path: Path) -> None:
    r = Recorder()
    engine = create_engine(
        "sqlite:///" + str(tmp_path / "data.db"),
        poolclass=observed_pool(r),
        pool_size=1,
        max_overflow=0,
        pool_timeout=2,
    )
    observe_database(engine, r)
    observe_database(engine, r)
    try:
        with engine.begin() as db:
            db.exec_driver_sql("create table sample (id integer primary key)")
            db.exec_driver_sql("insert into sample values (?)", [(i,) for i in range(100)])
        held = engine.connect()
        started = threading.Event()

        def work() -> None:
            started.set()
            with engine.connect() as db:
                page = read_page(
                    r,
                    lambda: (
                        db.exec_driver_sql("select id from sample order by id limit 10 offset 10")
                        .scalars()
                        .all()
                    ),
                )
                assert list(page) == list(range(10, 20))
                for i in range(10):
                    assert (
                        db.exec_driver_sql("select id from sample where id=?", (i,)).scalar() == i
                    )
                db.exec_driver_sql("insert into sample values(101)")
                db.rollback()
                assert db.exec_driver_sql("select count(*) from sample").scalar() == 100

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(work)
            assert started.wait(1)
            time.sleep(0.06)
            assert not result.done()
            held.close()
            result.result(3)
        assert r.counts["db.acquire"]["maxUs"] >= 30000
        assert r.counts["db.query"]["total"] == 15
        assert r.counts["db.noIdle"]["total"] >= 1
        assert r.stats["resultRows"] == 10
    finally:
        engine.dispose()


def test_sync_timeout_does_not_release_a_running_thread() -> None:
    async def run() -> None:
        r = Recorder()
        budget = JobBudget(r, 1, 0)
        stop = threading.Event()

        def work() -> bool:
            return stop.wait(2)

        try:
            with pytest.raises(TimeoutError):
                await budget.run_sync(work, timeout=0.05)
            with pytest.raises(Overloaded):
                await budget.run_sync(lambda: 123, timeout=0.1)
            assert budget.active == 1
        finally:
            stop.set()
        for _ in range(100):
            if not budget.active:
                break
            await asyncio.sleep(0.005)
        assert await budget.run_sync(lambda: 77, timeout=1) == 77
        assert budget.active == budget.waiting == 0
        assert r.counts["job.timeout"]["total"] == 1

    asyncio.run(run())


def test_metrics_wiring_installed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    from types import ModuleType

    from fastapi import FastAPI

    from app.core.metrics import setup_metrics

    calls: list[str] = []

    class Plug:
        def __init__(self, **kwargs: object) -> None:
            pass

        def instrument(self, app: FastAPI) -> "Plug":
            calls.append("instrument")
            return self

        def expose(self, app: FastAPI, **kwargs: object) -> None:
            calls.append("expose")

    module = ModuleType("prometheus_fastapi_instrumentator")
    vars(module)["Instrumentator"] = Plug
    monkeypatch.setitem(sys.modules, "prometheus_fastapi_instrumentator", module)
    app = create_app()
    setup_metrics(app)
    setup_metrics(app)
    assert calls == ["instrument", "expose"]


def test_pressure_starts_recovery_after_release() -> None:
    rec = Recorder()
    rec.set_pressure(True)
    for _ in range(64):
        rec.end(rec.begin("ok"))
    rec.set_pressure(False)
    for i in range(1, 17):
        rec.end(rec.begin("ok"))
        assert rec.mode == ("limited" if i < 8 else "recovering" if i < 16 else "normal")


def test_load_accounting_rejects_duplicate_missing_and_late_writes() -> None:
    def score(*indices: int, written: float = 2.0) -> str:
        rows = [
            dict(i=i, ok=True, dispatchMs=0.4, sentMs=1.0, writeDoneMs=written, entryMs=2.0)
            for i in indices
        ]
        result = summarize(rows, "burst", 500, 1, True, 20, 1, 1, 0.004, 0.001)
        return str(result["status"])

    assert score(0) == "PASS"
    assert score(0, written=2.0001) == "BLOCKED"
    for args in ((), (0, 0), (1,)):
        with pytest.raises(ValueError, match="序号"):
            score(*args)


def test_service_entry_gate_is_distinct_from_emission() -> None:
    def single(entry: float) -> str:
        rows = [dict(i=0, ok=True, dispatchMs=0.1, sentMs=0.3, writeDoneMs=0.5, entryMs=entry)]
        return str(summarize(rows, "burst", 500, 1, True, 20, 1, 1, 0.004, 0.001)["status"])

    assert single(2.00001) == "BLOCKED"
    assert single(2) == "PASS"
    # 本机 sendall 返回与对端接收没有严格先后关系。
    assert single(0.35) == "PASS"
    for value in (-1.0, float("nan"), float("inf"), 0.2):
        with pytest.raises(ValueError):
            single(value)


def test_batched_projection_keeps_every_value_and_releases_cursor() -> None:
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("create table t(n integer)")
            values = [(i * 13) % 37 for i in range(2053)]
            conn.exec_driver_sql("insert into t values (?)", [(i,) for i in values])
            cursor = conn.exec_driver_sql("select n from t order by rowid")
            assert ordered_ids(cursor) == values
            assert cursor.closed
            assert ordered_ids(conn.exec_driver_sql("select n from t where 0")) == []
    finally:
        engine.dispose()


def test_queue_requires_local_ingress_clock() -> None:
    r = Recorder()
    for x in [None, {}, {"enqueuedNs": True}, {"enqueuedNs": 0}, {"enqueuedNs": 3000}]:
        r.ingress(x, 2000)
    assert r.stats["queueUnavailable"] == 5
    assert "http.queue" not in r.counts
    r.ingress({"enqueuedNs": 1_000_000}, 31_000_000)
    assert r.counts["http.queue"]["sumUs"] == 30_000
