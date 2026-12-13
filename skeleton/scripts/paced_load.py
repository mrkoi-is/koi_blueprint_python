"""在两个本地进程之间执行既定的四阶段请求，核对调度、写入完成与处理入口。"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import multiprocessing as mp
import socket
import sys
import time
from pathlib import Path
from typing import Any

PHASES = (("normal", 50, 20), ("burst", 500, 100), ("sustained", 150, 300), ("recover", 50, 30))


def server(project, port, halt, size, enabled):
    sys.path.insert(0, str(project))
    from contextvars import ContextVar

    import uvicorn
    from sqlalchemy import create_engine

    from app.core.db import ordered_ids
    from app.core.performance import PerformanceMiddleware, observe_database
    from app.main import create_app

    app = create_app()
    db = create_engine("sqlite://")
    with db.begin() as c:
        c.exec_driver_sql("create table items (id integer primary key)")
        c.exec_driver_sql("insert into items values (?)", [(i,) for i in range(size)])
    if enabled:
        observe_database(db, app.state.performance)
    else:
        app.user_middleware[:] = [m for m in app.user_middleware if m.cls != PerformanceMiddleware]

    asgi_start: ContextVar[int] = ContextVar("asgi_start")
    expected = list(range(size))

    async def ingress(scope, receive, send):
        token = asgi_start.set(time.monotonic_ns())
        try:
            await app(scope, receive, send)
        finally:
            asgi_start.reset(token)

    @app.get("/fixture")
    async def fixture():
        entry = time.monotonic_ns()
        with db.connect() as c:
            acquired = time.monotonic_ns()
            cursor = c.exec_driver_sql("select id from items order by id")
            selected = time.monotonic_ns()
            items = ordered_ids(cursor)
            fetched = time.monotonic_ns()
        if items != expected:
            raise RuntimeError("数据不一致")
        return {
            "count": len(items),
            "entered": entry,
            "asgi": asgi_start.get(),
            "acquireMs": (acquired - entry) / 1e6,
            "selectMs": (selected - acquired) / 1e6,
            "fetchMs": (fetched - selected) / 1e6,
            "workMs": (time.monotonic_ns() - entry) / 1e6,
        }

    async def start():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            config = uvicorn.Config(ingress, access_log=False, log_level="error", lifespan="off")
            uv = uvicorn.Server(config)
            task = asyncio.create_task(uv.serve(sockets=[sock]))
            while not uv.started:
                if task.done():
                    await task
                    raise RuntimeError("服务启动失败")
                await asyncio.sleep(0.01)
            port.send(sock.getsockname()[1])
            while not halt.is_set() and not task.done():
                await asyncio.sleep(0.025)
            uv.should_exit = True
            await task

    try:
        asyncio.run(start())
    finally:
        db.dispose()


def p95(nums):
    return round(sorted(nums)[math.ceil(0.95 * len(nums)) - 1], 4) if nums else None


def timed_rounds(port: int, size: int, enabled: bool, n: int):
    """仅连接自建回环服务。固定计划，不根据响应速度调整下一次计划时间。"""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    from http.client import HTTPResponse
    from queue import Empty, LifoQueue
    from threading import Barrier

    channels = 12
    available = LifoQueue()
    packet = (
        f"GET /fixture HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        "Accept: */*\r\nAccept-Encoding: gzip, deflate\r\nConnection: keep-alive\r\n"
        "User-Agent: koi-load/1.0\r\n\r\n"
    ).encode("ascii")

    def collect(conn, row, due, start):
        try:
            conn.settimeout(max(0.0001, 2 - (time.monotonic_ns() - start) / 1e9))
            with HTTPResponse(conn) as reply:
                reply.begin()
                value = json.loads(reply.read())
                finished = time.monotonic_ns()
                row.update(
                    ok=reply.status == 200
                    and value["count"] == size
                    and finished - start <= 2_000_000_000,
                    entryMs=(value["entered"] - due) / 1e6,
                    asgiMs=(value["asgi"] - due) / 1e6,
                    routingMs=(value["entered"] - value["asgi"]) / 1e6,
                    acquireMs=value["acquireMs"],
                    selectMs=value["selectMs"],
                    fetchMs=value["fetchMs"],
                    workMs=value["workMs"],
                )
            if not reply.will_close:
                available.put(conn)
        except Exception as exc:
            row["error"] = type(exc).__name__
        finally:
            row["elapsedMs"] = (time.monotonic_ns() - start) / 1e6

    with ExitStack() as stack:
        for _ in range(channels):
            sock = stack.enter_context(socket.create_connection(("127.0.0.1", port), timeout=2))
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            available.put(sock)
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=channels))
        ready = Barrier(channels + 1, timeout=5)
        workers = [pool.submit(ready.wait) for _ in range(channels)]
        ready.wait()
        for w in workers:
            w.result()
        warm = available.get_nowait()
        warm.sendall(packet)
        with HTTPResponse(warm) as res:
            res.begin()
            if res.status != 200 or json.loads(res.read())["count"] != size:
                raise RuntimeError("预热失败")
        available.put(warm)
        for phase, rate, count in PHASES:
            rows = [{"i": i, "ok": False} for i in range(count)]
            futures = []
            cpu_start = time.process_time_ns()
            epoch = time.monotonic_ns() + 30_000_000
            peak = 0
            for i, state in enumerate(rows):
                due = epoch + round(i * 1e9 / rate)
                before_wait = time.monotonic_ns()
                last_wake = before_wait
                # 按原定绝对时刻分段唤醒，最多只在最后 200 微秒主动等待。
                # 长休眠的唤醒误差会挤占下一次发送窗口，迟发不得重置计划。
                while (left := due - time.monotonic_ns()) > 200_000:
                    time.sleep(min(1_000_000, left - 200_000) / 1e9)
                    last_wake = time.monotonic_ns()
                while time.monotonic_ns() < due:
                    pass
                start = time.monotonic_ns()
                state["dispatchMs"] = (start - due) / 1e6
                state["beforeWaitMs"] = (before_wait - due) / 1e6
                state["lastWakeMs"] = (last_wake - due) / 1e6
                try:
                    conn = available.get_nowait()
                except Empty:
                    state["error"] = "no_ready_channel"
                    continue
                try:
                    peak = max(peak, channels - available.qsize())
                    state["sentMs"] = (time.monotonic_ns() - due) / 1e6
                    conn.sendall(packet)
                    state["writeDoneMs"] = (time.monotonic_ns() - due) / 1e6
                    futures.append(pool.submit(collect, conn, state, due, start))
                except OSError as exc:
                    state["error"] = type(exc).__name__
            for future in futures:
                future.result(timeout=3)
            elapsed = (time.monotonic_ns() - epoch) / 1e9
            cpu = (time.process_time_ns() - cpu_start) / 1e9
            yield summarize(rows, phase, rate, count, enabled, size, n, peak, elapsed, cpu)


def summarize(
    rows: list[dict[str, Any]],
    phase: str,
    rate: int,
    count: int,
    enabled: bool,
    size: int,
    n: int,
    peak: int,
    elapsed: float,
    cpu: float,
) -> dict[str, Any]:
    def valid(k):
        return sum(k in x and 0 <= x[k] <= 1000 / rate for x in rows)

    if (
        type(rate) is not int
        or rate <= 0
        or type(count) is not int
        or count <= 0
        or len(rows) != count
        or any(type(x.get("i")) is not int for x in rows)
        or {x["i"] for x in rows} != set(range(count))
    ):
        raise ValueError("序号缺失、重复或超出本段计划")
    ok = sum(x["ok"] for x in rows)
    sent = sum("writeDoneMs" in x for x in rows)
    for row in rows:
        if row["ok"] and not (0 <= row["dispatchMs"] <= row["sentMs"] <= row["writeDoneMs"]):
            raise ValueError("发送时间顺序无效")
        if row["ok"]:
            entry = row.get("entryMs")
            arrived = row.get("asgiMs", entry)
            if (
                not all(
                    type(x) in (int, float) and math.isfinite(x)
                    for x in (entry, arrived, row["writeDoneMs"])
                )
                or not row["sentMs"] <= arrived <= entry
            ):
                raise ValueError("入口时间缺失或无效")
    zero_late = all(valid(field) == count for field in ("dispatchMs", "sentMs", "writeDoneMs"))
    failed = ok != count or sent != count or len(rows) != count
    return dict(
        round=n,
        enabled=enabled,
        rows=size,
        phase=phase,
        rate=rate,
        planned=count,
        sent=sent,
        success=ok,
        failed=count - ok,
        pending=0,
        peak=peak,
        dispatchOnTime=valid("dispatchMs"),
        sendOnTime=valid("sentMs"),
        writeOnTime=valid("writeDoneMs"),
        entryWithinInterval=valid("entryMs"),
        emissionStatus="FAIL" if failed else ("PASS" if zero_late else "BLOCKED"),
        entryStatus="FAIL" if failed else ("PASS" if valid("entryMs") == count else "BLOCKED"),
        elapsedSeconds=elapsed,
        throughput=ok / max(elapsed, count / rate),
        driverCpuSeconds=cpu,
        p95={
            k: p95([x[k] for x in rows if k in x])
            for k in (
                "dispatchMs",
                "sentMs",
                "writeDoneMs",
                "asgiMs",
                "routingMs",
                "entryMs",
                "acquireMs",
                "selectMs",
                "fetchMs",
                "workMs",
                "elapsedMs",
            )
        },
        status="FAIL"
        if failed
        else ("PASS" if zero_late and valid("entryMs") == count else "BLOCKED"),
        samples=rows,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    root = args.project.resolve(strict=True)
    if not (root / "app/core/performance.py").is_file():
        parser.error("缺服务入口")
    ctx = mp.get_context("spawn")
    status = 0
    with args.output.open("x") as f:
        for n in range(1, 4):
            for size in (20, 2000):
                for on in (False, True) if n % 2 else (True, False):
                    port, notify = ctx.Pipe(duplex=False)
                    stop = ctx.Event()
                    proc = ctx.Process(target=server, args=(root, notify, stop, size, on))
                    proc.start()
                    notify.close()
                    try:
                        if not port.poll(20):
                            raise TimeoutError("启动超时")
                        for result in timed_rounds(port.recv(), size, on, n):
                            print(json.dumps(result), file=f, flush=True)
                            print(
                                n,
                                size,
                                on,
                                result["phase"],
                                result["success"],
                                result["sendOnTime"],
                                result["entryWithinInterval"],
                                result["status"],
                                flush=True,
                            )
                            if result["status"] == "FAIL":
                                status = 1
                            elif result["status"] == "BLOCKED" and not status:
                                status = 2
                    finally:
                        stop.set()
                        port.close()
                        proc.join(6)
                        if proc.is_alive():
                            proc.terminate()
                            proc.join(3)
                        if proc.exitcode != 0:
                            raise RuntimeError("子进程异常")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
