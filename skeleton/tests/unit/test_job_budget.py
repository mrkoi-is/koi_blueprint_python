import asyncio

import pytest

from app.core.job_budget import JobBudget, Overloaded
from app.core.performance import Recorder


def test_queue() -> None:
    async def scenario() -> None:
        records = Recorder()
        jobs = JobBudget(records, concurrency=1, queue=1)
        started = asyncio.Event()
        release = asyncio.Event()
        attempts = 0

        async def work() -> int:
            nonlocal attempts
            attempts += 1
            started.set()
            await release.wait()
            return 42

        first = asyncio.create_task(jobs.run(work, timeout=2))
        await asyncio.wait_for(started.wait(), 1)
        second = asyncio.create_task(jobs.run(work, timeout=2))
        await asyncio.sleep(0)
        assert (jobs.active, jobs.waiting, jobs.peak_waiting) == (1, 1, 1)
        with pytest.raises(Overloaded):
            await jobs.run(work, timeout=2)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        with pytest.raises(TimeoutError):
            await jobs.run(work, timeout=0.003)
        release.set()
        assert await first == 42
        assert await jobs.run(work, timeout=1) == 42
        assert not jobs.active and not jobs.waiting and attempts == 2
        stats = records.snapshot()["counters"]
        assert stats["job.queue"]["rejected"] == 1
        assert stats["job.queue"]["cancelled"] == 1
        assert stats["job.timeout"]["total"] == 1
        assert stats["job.run"]["total"] == 2

    asyncio.run(scenario())
