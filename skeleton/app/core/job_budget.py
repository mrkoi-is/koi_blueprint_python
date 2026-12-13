"""单事件循环的异步任务并发和排队限制。由应用按工作类型共享一个实例。"""

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import copy_context
from typing import TypeVar

from app.core.performance import Recorder, current_trace

T = TypeVar("T")


class Overloaded(Exception):
    """工作已被明确拒绝，调用端应据业务语义决定是否重试。"""


class JobBudget:
    def __init__(self, recorder: Recorder, concurrency: int, queue: int) -> None:
        if concurrency < 1 or queue < 0:
            raise ValueError("invalid concurrency or queue capacity")
        self.recorder = recorder
        self.slots = asyncio.Semaphore(concurrency)
        self.capacity = concurrency + queue
        self.active = self.waiting = self.peak_waiting = 0

    async def run(self, operation: Callable[[], Awaitable[T]], *, timeout: float) -> T:
        """包括排队的总时限。仅接收支持协作取消的操作，不自动重试副作用。"""
        return await self._execute(operation, None, timeout)

    async def run_sync(self, operation: Callable[[], T], *, timeout: float) -> T:
        """线程超时不能强杀。真实工作退出前始终占槽，排队超时的任务不提交。"""
        return await self._execute(None, operation, timeout)

    def _release_thread[U](self, future: asyncio.Future[U]) -> None:
        if not future.cancelled():
            future.exception()
        self.active -= 1
        self.slots.release()

    async def _execute(
        self,
        operation: Callable[[], Awaitable[T]] | None,
        sync: Callable[[], T] | None,
        timeout: float,
    ) -> T:
        if not 0 < timeout < float("inf"):
            raise ValueError("timeout must be positive and finite")
        thread: asyncio.Future[T] | None = None
        wait = self.recorder.begin("job.queue")
        if self.waiting + self.active >= self.capacity:
            self.recorder.end(wait, "rejected")
            raise Overloaded()
        self.waiting += 1
        if self.slots.locked():
            self.peak_waiting = max(self.peak_waiting, self.waiting)
        running = None
        token = current_trace.set(wait.trace)
        try:
            async with asyncio.timeout(timeout):
                await self.slots.acquire()
                self.waiting -= 1
                self.active += 1
                self.recorder.end(wait)
                running = self.recorder.begin("job.run")
                if sync is not None:
                    context = copy_context()
                    thread = asyncio.get_running_loop().run_in_executor(
                        None, lambda: context.run(sync)
                    )
                    result = await asyncio.shield(thread)
                elif operation is not None:
                    result = await operation()
                else:
                    raise ValueError("missing job")
                self.recorder.end(running)
                return result
        except asyncio.CancelledError:
            self.recorder.end(running or wait, "cancelled")
            raise
        except TimeoutError:
            self.recorder.end(running or wait, "failed")
            self.recorder.end(self.recorder.begin("job.timeout"), "failed")
            raise
        except Exception:
            self.recorder.end(running or wait, "failed")
            raise
        finally:
            current_trace.reset(token)
            if running is None:
                self.waiting -= 1
            elif thread is not None and not thread.done():
                thread.add_done_callback(self._release_thread)
            else:
                if thread is not None and not thread.cancelled():
                    thread.exception()
                self.active -= 1
                self.slots.release()
