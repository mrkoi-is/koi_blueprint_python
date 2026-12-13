import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError

from app.core.performance import Recorder, observe_database
from app.main import create_app


def test_storm() -> None:
    recorder = Recorder()
    for _ in range(4000):
        recorder.end(recorder.begin("search"), "failed")
    data = recorder.snapshot()
    assert data["total"] == 4000 and data["merged"] > 3500
    assert data["mode"] == "limited" and data["groups"][0]["total"] == 4000
    assert len(data["recent"]) == 8
    assert len(data["details"]) <= 128
    for _ in range(16):
        recorder.end(recorder.begin("ok"))
    assert recorder.mode == "normal"


def test_database() -> None:
    engine = create_engine("sqlite://")
    r = Recorder()
    observe_database(engine, r)
    with engine.connect() as c:
        c.exec_driver_sql("select 1")
        with pytest.raises(SQLAlchemyError):
            c.exec_driver_sql("select * from missing_table")
    data = r.snapshot()
    assert data["counters"]["db.query"]["total"] == 2
    assert data["counters"]["db.query"]["failed"] == 1
    assert data["counters"]["db.held"]["total"] == 1
    assert "missing_table" not in json.dumps(data)
    engine.dispose()


def test_http() -> None:
    app = create_app()
    client = TestClient(app)
    tid = "b" * 32
    assert client.get("/health", headers={"X-Koi-Trace": tid}).headers["x-koi-trace"] == tid
    assert client.get("/missing", headers={"X-Koi-Trace": "bad"}).status_code == 404
    data = app.state.performance.snapshot()
    assert data["counters"]["http.request"]["failed"] == 1
    assert data["details"][0]["id"] == tid
    assert data["counters"]["http.toHeaders"]["total"] == 2
    assert data["counters"]["http.send"]["total"] == 2
    assert "missing" not in json.dumps(data)
    client.close()


def test_offline() -> None:
    r = Recorder()

    async def fail(_: object) -> None:
        raise OSError("offline")

    r.sender = fail
    r.end(r.begin("job"), "failed")
    assert not asyncio.run(r.flush())
    assert r.snapshot()["pending"] == 1
    assert not asyncio.run(r.flush())
    assert r.snapshot()["exportFailures"] == 1
