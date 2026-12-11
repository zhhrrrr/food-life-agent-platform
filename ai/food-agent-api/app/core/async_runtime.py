"""Run admission and bounded bridges for legacy I/O."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator
from dataclasses import dataclass
from functools import partial
from typing import Any, NamedTuple

from fastapi import HTTPException

from app.tools.runtime import get_tool_pool


class RunTask(NamedTuple):
    fingerprint: str
    task: asyncio.Task
    admission: asyncio.Future | None


class RunTasks:
    def __init__(self, capacity: int = 4) -> None:
        self.capacity = capacity
        self.tasks: dict[str, RunTask] = {}
        self.lock = asyncio.Lock()
        self.closing = False

    async def submit(self, key: str, fingerprint: str, work: Callable[[], Awaitable], *,
                     admission: asyncio.Future | None = None) -> RunTask:
        async with self.lock:
            if self.closing:
                raise HTTPException(503, "运行服务正在停止，请稍后恢复。")
            current = self.tasks.get(key)
            if current is not None and not current.task.done():
                if current.fingerprint != fingerprint:
                    raise HTTPException(409, "运行正在执行，请订阅进度或稍后恢复。")
                return current
            active = sum(not entry.task.done() for entry in self.tasks.values())
            if active >= self.capacity:
                raise HTTPException(503, "运行容量已满，请稍后重试。")
            task = asyncio.create_task(work(), name=f"agent-run:{key.rsplit(':', 1)[-1]}")
            entry = self.tasks[key] = RunTask(fingerprint, task, admission)
            task.add_done_callback(partial(self._forget, key))
            return entry

    def _forget(self, key: str, task: asyncio.Task) -> None:
        current = self.tasks.get(key)
        if current is not None and current.task is task:
            self.tasks.pop(key)
            if current.admission is not None and not current.admission.done():
                current.admission.set_exception(HTTPException(503, "运行服务正在停止，请稍后恢复。"))
        if not task.cancelled():
            task.exception()

    async def aclose(self, grace_seconds: float = 2) -> None:
        async with self.lock:
            self.closing = True
            active = {entry.task for entry in self.tasks.values() if not entry.task.done()}
        if active:
            _, pending = await asyncio.wait(active, timeout=grace_seconds)
            for task in pending:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)


async def run_blocking(function: Callable, /, *args, namespace="runtime-io", workers=8,
                       operation_id="", **kwargs) -> Any:
    pool = get_tool_pool(workers, namespace=namespace)
    # Await cancellation cancels a queued call. A running call owns its slot until it exits.
    return await asyncio.wrap_future(pool.submit(partial(function, *args, **kwargs), operation_id))


@dataclass(frozen=True)
class IOCall:
    sync: Callable | None
    async_: Callable | None = None


def io_call(sync: Callable | None, async_: Callable | None, /, *args, **kwargs) -> IOCall:
    return IOCall(partial(sync, *args, **kwargs) if sync is not None else None,
                  partial(async_, *args, **kwargs) if async_ is not None else None)


def method_io(owner, name: str, /, *args, **kwargs) -> IOCall:
    return io_call(getattr(owner, name, None), getattr(owner, "a" + name, None), *args, **kwargs)


def run_sync_flow(flow: Generator[IOCall, Any, Any]) -> Any:
    try:
        call = next(flow)
        while True:
            try:
                result = call.sync()
            except BaseException as exc:
                call = flow.throw(exc)
            else:
                call = flow.send(result)
    except StopIteration as done:
        return done.value
    finally:
        flow.close()


async def run_async_flow(flow: Generator[IOCall, Any, Any]) -> Any:
    try:
        call = next(flow)
        while True:
            try:
                result = await (call.async_() if call.async_ else run_blocking(call.sync))
            except BaseException as exc:
                call = flow.throw(exc)
            else:
                call = flow.send(result)
    except StopIteration as done:
        return done.value
    finally:
        flow.close()
