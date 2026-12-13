"""Bounded, per-process local traces. No request path, payload or SQL text is kept."""

import asyncio
import contextvars
import re
import threading
import time
import uuid
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal, cast

from sqlalchemy import event
from sqlalchemy.engine import Engine
from starlette.types import ASGIApp, Message, Receive, Scope, Send

current_trace: contextvars.ContextVar[str] = contextvars.ContextVar("trace", default="")
current_parent: contextvars.ContextVar[str] = contextvars.ContextVar("parent", default="")
current_attempt: contextvars.ContextVar[int] = contextvars.ContextVar("attempt", default=1)
Sender = Callable[[list[dict[str, Any]]], Awaitable[None]]
Outcome = Literal["ok", "failed", "cancelled", "rejected"]


@dataclass(frozen=True, slots=True)
class Span:
    action: str
    start_ns: int
    trace: str
    span: str
    parent: str = ""
    attempt: int = 1


class Recorder:
    """Retain counters, context around anomalies, and a small export queue."""

    def __init__(self, slow_ms: float = 200) -> None:
        self.slow_ms = slow_ms
        self.lock = threading.RLock()
        self.counts: dict[str, Counter[str]] = {}
        self.groups: dict[str, dict[str, Any]] = {}
        self.recent: deque[dict[str, Any]] = deque(maxlen=8)
        self.details: deque[dict[str, Any]] = deque(maxlen=128)
        self.pending: deque[dict[str, Any]] = deque(maxlen=64)
        self.stats: Counter[str] = Counter()
        self.mode = "normal"
        self.streak = self.quiet = self.follow = 0
        self.pressure = False
        self.sender: Sender | None = None
        self.busy = False
        self.next_retry = 0.0
        self.backoff = 0.5

    def begin(
        self,
        action: str,
        trace: str = "",
        *,
        parent_span: str | None = None,
        attempt: int | None = None,
    ) -> Span:
        parent = trace or current_trace.get()
        inherited = not trace or trace == current_trace.get()
        ancestor = (
            parent_span if parent_span is not None else (current_parent.get() if inherited else "")
        )
        number = attempt if attempt is not None else (current_attempt.get() if inherited else 1)
        linked = bool(re.fullmatch("[0-9a-f]{32}", parent))
        return Span(
            action,
            time.monotonic_ns(),
            parent if re.fullmatch("[0-9a-f]{32}", parent) else uuid.uuid4().hex,
            uuid.uuid4().hex[:16],
            ancestor if linked and re.fullmatch("[0-9a-f]{16}", ancestor) else "",
            number if linked and 1 <= number <= 999 else 1,
        )

    def ingress(self, extension: object, entered: int) -> None:
        sent: object = (
            cast(dict[str, object], extension).get("enqueuedNs")
            if isinstance(extension, dict)
            else None
        )
        if type(sent) is not int or not 0 < sent <= entered:
            with self.lock:
                self.stats["queueUnavailable"] += 1
            return
        span = self.begin("http.queue")
        self.end(
            Span(span.action, sent, span.trace, span.span, span.parent, span.attempt),
            finish_ns=entered,
        )

    def set_pressure(self, active: bool) -> None:
        with self.lock:
            self.pressure = active
            if active:
                self.mode = "limited"
                self.quiet = 0

    def _advance(self, bad: bool) -> None:
        self.streak = self.streak + 1 if bad else 0
        self.quiet = 0 if bad or self.pressure else self.quiet + 1
        if self.pressure or self.streak >= 32:
            self.mode = "limited"
        elif self.quiet >= 16:
            self.mode = "normal"
        elif self.quiet >= 8 and self.mode != "normal":
            self.mode = "recovering"
        elif self.streak >= 4 and self.mode != "limited":
            self.mode = "burst"

    def _keep(self, row: dict[str, Any]) -> None:
        if row in list(self.details)[-9:]:
            return
        if len(self.details) == self.details.maxlen:
            self.stats["dropped"] += 1
        self.details.append(row)
        if self.sender and self.mode != "limited":
            if len(self.pending) == self.pending.maxlen:
                self.stats["exportDropped"] += 1
            self.pending.append(row)

    def _group(self, row: dict[str, Any]) -> None:
        key = row["action"] + "." + row["outcome"]
        if key not in self.groups:
            if len(self.groups) >= 64:
                del self.groups[next(iter(self.groups))]
                self.stats["dropped"] += 1
            self.groups[key] = dict(first=row, worst=row, total=0)
        group = self.groups[key]
        group["total"] += 1
        if row["durationMs"] > group["worst"]["durationMs"]:
            group["worst"] = row
        if self.mode != "normal" and group["total"] > 3 and group["total"] % 32:
            self.stats["merged"] += 1
            return
        if self.mode != "limited":
            for before in self.recent:
                self._keep(before)
            self.follow = 4
        self._keep(row)

    def end(self, span: Span, outcome: Outcome = "ok", *, finish_ns: int | None = None) -> None:
        duration = (
            (finish_ns if finish_ns is not None else time.monotonic_ns()) - span.start_ns
        ) / 1_000_000
        with self.lock:
            key = span.action
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,63}", key) or (
                len(self.counts) >= 63 and key not in self.counts
            ):
                key = "other"
            counter = self.counts.setdefault(key, Counter())
            counter[outcome] += 1
            counter["total"] += 1
            if duration > self.slow_ms:
                counter["slow"] += 1
            counter["sumUs"] += round(duration * 1000)
            counter["maxUs"] = max(counter["maxUs"], round(duration * 1000))
            self.stats["total"] += 1
            row = dict(
                schema=1,
                action=key,
                id=span.trace,
                span=span.span,
                parentSpan=span.parent or None,
                attempt=span.attempt,
                sampleReason="incident"
                if duration > self.slow_ms or outcome in ("failed", "rejected")
                else (
                    "context"
                    if self.follow
                    else ("periodic" if self.stats["total"] % 16 == 1 else "recent")
                ),
                atMs=time.time_ns() // 1_000_000,
                durationMs=duration,
                outcome=outcome,
            )
            bad = duration > self.slow_ms or outcome in ("failed", "rejected")
            self._advance(bad)
            if bad:
                self._group(row)
            elif self.mode != "limited" and (self.follow or self.stats["total"] % 16 == 1):
                self.follow = max(0, self.follow - 1)
                self._keep(row)
            else:
                self.stats["skipped"] += 1
            self.recent.append(row)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return deepcopy(
                dict(
                    schema=1,
                    mode=self.mode,
                    counters=self.counts,
                    groups=list(self.groups.values()),
                    recent=list(self.recent),
                    details=list(self.details),
                    pending=len(self.pending),
                    **self.stats,
                )
            )

    async def flush(self) -> bool:
        with self.lock:
            send = self.sender
            if (
                not send
                or self.busy
                or self.mode == "limited"
                or not self.pending
                or time.monotonic() < self.next_retry
            ):
                return False
            self.busy = True
            batch = [self.pending.popleft() for _ in range(min(16, len(self.pending)))]
        try:
            await asyncio.wait_for(send(deepcopy(batch)), timeout=2)
        except (Exception, asyncio.CancelledError) as exc:
            with self.lock:
                self.stats["exportFailures"] += 1
                self.stats["exportDropped"] += max(0, len(self.pending) + len(batch) - 64)
                self.pending.extendleft(reversed(batch))
                self.next_retry = time.monotonic() + self.backoff
                self.backoff = min(self.backoff * 2, 30.0)
            if isinstance(exc, asyncio.CancelledError):
                raise
            return False
        finally:
            with self.lock:
                self.busy = False
        self.backoff = 0.5
        return True


class PerformanceMiddleware:
    def __init__(self, app: ASGIApp, recorder: Recorder) -> None:
        self.app = app
        self.recorder = recorder
        self.export_task: asyncio.Task[bool] | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        entered = time.monotonic_ns()
        header = dict(scope["headers"]).get(b"x-koi-trace", b"").decode("latin1")
        headers = dict(scope["headers"])
        inherited = headers.get(b"x-koi-parent", b"").decode("latin1")
        seq = headers.get(b"x-koi-attempt", b"1")
        attempt = int(seq) if re.fullmatch(rb"[1-9][0-9]{0,2}", seq) else 1
        span = self.recorder.begin("http.request", header, parent_span=inherited, attempt=attempt)
        parent_token = current_parent.set(span.span)
        attempt_token = current_attempt.set(span.attempt)
        token = current_trace.set(span.trace)
        outcome: Outcome = "failed"
        status = 500
        # 仅信任同机 ASGI 宿主的单调时钟扩展。无值时显式标为缺测。
        self.recorder.ingress(scope.get("extensions", {}).get("koi.ingress"), entered)
        first = self.recorder.begin("http.toHeaders")
        headers_sent = False
        body: Span | None = None

        async def deliver(message: Message) -> None:
            nonlocal outcome, status, body, headers_sent
            if message["type"] == "http.response.start":
                status = message["status"]
                self.recorder.end(first)
                headers_sent = True
                body = self.recorder.begin("http.send")
                message["headers"] = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != b"x-koi-trace"
                ]
                message["headers"].append((b"x-koi-trace", span.trace.encode()))
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                outcome = "ok" if status < 400 else "failed"
                if body is not None:
                    self.recorder.end(body)
                    body = None

        try:
            await self.app(scope, receive, deliver)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception:
            outcome = "failed"
            raise
        finally:
            if body is not None:
                self.recorder.end(body, outcome)
            if not headers_sent:
                self.recorder.end(first, outcome)
            current_attempt.reset(attempt_token)
            current_parent.reset(parent_token)
            current_trace.reset(token)
            self.recorder.end(span, outcome)
            if self.recorder.sender and (self.export_task is None or self.export_task.done()):
                self.export_task = asyncio.create_task(self.recorder.flush())


def observe_database(engine: Engine, recorder: Recorder) -> None:
    owner = getattr(engine, "_koi_recorder", None)
    if owner is recorder:
        return
    if owner is not None:
        raise ValueError("数据库引擎已绑定其他记录器")

    def start(_conn: Any, _cursor: Any, _text: Any, _params: Any, ctx: Any, _many: bool) -> None:
        ctx.koi_span = recorder.begin("db.query")

    def finished(ctx: Any, status: Outcome) -> None:
        span = getattr(ctx, "koi_span", None)
        if isinstance(span, Span):
            ctx.koi_span = None
            recorder.end(span, status)

    def success(_conn: Any, _cursor: Any, _text: Any, _params: Any, ctx: Any, _many: bool) -> None:
        finished(ctx, "ok")

    def failure(ctx: Any) -> None:
        finished(ctx.execution_context, "failed")

    def checkout(_db: Any, record: Any, _proxy: Any) -> None:
        record.info["koi_hold"] = recorder.begin("db.held")

    def checkin(_db: Any, record: Any) -> None:
        held = record.info.pop("koi_hold", None)
        if isinstance(held, Span):
            recorder.end(held)

    event.listen(engine, "checkout", checkout)
    event.listen(engine, "checkin", checkin)
    event.listen(engine, "before_cursor_execute", start)
    event.listen(engine, "after_cursor_execute", success)
    event.listen(engine, "handle_error", failure)
    vars(engine)["_koi_recorder"] = recorder
