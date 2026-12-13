"""本地 ASGI 固定到达率测量。仅使用内存数据库，不访问部署服务。"""

import argparse
import asyncio
import json
import logging
import math
import time
from typing import Any

from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine

from app.core.db import ordered_ids
from app.core.performance import PerformanceMiddleware, observe_database
from app.main import create_app


def percentile(values: list[float], level: float) -> float:
    return round(sorted(values)[math.ceil(level * len(values)) - 1], 4)


async def run(enabled: bool, size: int) -> dict[str, Any]:
    app = create_app()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    recorder = app.state.performance
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("create table items (id integer primary key)")
        conn.exec_driver_sql("insert into items values (?)", [(i,) for i in range(size)])
    if enabled:
        observe_database(engine, recorder)
    else:
        app.user_middleware[:] = [m for m in app.user_middleware if m.cls != PerformanceMiddleware]

    expected = list(range(size))

    @app.get("/fixture")
    async def fixture() -> dict[str, int]:
        with engine.connect() as connection:
            rows = ordered_ids(connection.exec_driver_sql("select id from items order by id"))
            if rows != expected:
                raise RuntimeError("数据不一致")
        return {"count": len(rows)}

    report: dict[str, Any] = {"enabled": enabled, "rows": size, "samples": []}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://in-process"
    ) as client:
        await client.get("/fixture")
        for name, rate, count in (
            ("normal", 50, 20),
            ("burst", 500, 100),
            ("sustained", 150, 300),
            ("recover", 50, 30),
        ):
            lag: list[float] = []
            times: list[float] = []
            pending = peak = errors = 0

            async def issue(deadline: float, lag: list[float], times: list[float]) -> None:
                nonlocal pending, peak, errors
                await asyncio.sleep(max(0, deadline - time.perf_counter()))
                now = time.perf_counter()
                lag.append((now - deadline) * 1000)
                pending += 1
                peak = max(peak, pending)
                try:
                    async with asyncio.timeout(2):
                        response = await client.get("/fixture")
                        if response.status_code != 200 or response.json().get("count") != size:
                            errors += 1
                        else:
                            times.append((time.perf_counter() - now) * 1000)
                except TimeoutError:
                    errors += 1
                finally:
                    pending -= 1

            start = time.perf_counter()
            async with asyncio.TaskGroup() as group:
                for i in range(count):
                    group.create_task(issue(start + i / rate, lag, times))
            elapsed = time.perf_counter() - start
            report["samples"].append(
                dict(
                    phase=name,
                    rate=rate,
                    planned=count,
                    sent=len(lag),
                    failed=errors,
                    pending=pending,
                    peak=peak,
                    success=len(times),
                    throughput=round(len(times) / max(elapsed, count / rate), 2),
                    p95Ms=percentile(times, 0.95) if times else None,
                    p99Ms=percentile(times, 0.99) if times else None,
                    dispatchP95Ms=percentile(lag, 0.95),
                    deliveredOnTime=sum(1 for v in lag if v <= 1000 / rate),
                )
            )
    engine.dispose()
    report["counters"] = recorder.snapshot()["counters"]
    return report


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, choices=range(1, 21), default=1)
    parser.add_argument("--max-late-pct", type=float, default=0)
    args = parser.parse_args()
    if not 0 <= args.max_late_pct < 100:
        parser.error("迟发容忍度必须在 0 至 100 之间且小于 100")
    complete = True
    ok = True
    for number in range(args.rounds):
        for size in (20, 2000):
            for enabled in (True, False) if number % 2 else (False, True):
                report = await run(enabled, size)
                for phase in report["samples"]:
                    missed = phase["sent"] - phase["deliveredOnTime"]
                    valid = (
                        phase["sent"] == phase["planned"]
                        and missed * 100 <= args.max_late_pct * phase["sent"]
                    )
                    phase["arrivalStatus"] = "PASS" if valid else "BLOCKED"
                    complete = complete and valid
                print(
                    json.dumps({"round": number + 1, "maxLatePct": args.max_late_pct, **report}),
                    flush=True,
                )
                for record in report["samples"]:
                    if (
                        record["planned"] != record["success"]
                        or record["pending"]
                        or record["failed"]
                    ):
                        ok = False
    return 1 if not ok else (0 if complete else 2)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
