from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextvars import copy_context
from dataclasses import replace

import httpx
from langsmith import traceable
from pydantic import ValidationError

from app.core.config import get_settings
from app.core.langsmith import redact, trace_inputs
from app.core.metrics import TOOL_EXECUTIONS, TOOL_DURATION, TOOL_RETRIES
from app.tools.budget import CURRENT_TOOL_BUDGET, CURRENT_TOOL_DEADLINE, ToolBudget, ToolBudgetExceeded, tool_deadline
from app.tools.models import ToolCall, ToolContext, ToolExecution
from app.tools.registry import ToolRegistry
from app.tools.runtime import ToolAlreadyRunning, ToolCapacityExceeded, ToolRuntimeClosed, get_tool_pool

logger = logging.getLogger("food_agent.tools.executor")


class ToolExecutor:
    def __init__(self, registry: ToolRegistry, max_calls: int | None = None, *, settings=None, pool=None) -> None:
        self.registry = registry
        self.settings = settings or get_settings()
        self.max_calls = max_calls if max_calls is not None else self.settings.tool_max_calls
        if self.max_calls <= 0:
            raise ValueError("max_calls must be positive")
        self._pool = pool

    def execute(self, calls: list[ToolCall], context: ToolContext) -> list[ToolExecution]:
        scheduled, remainder = self._prepare_batch(calls, context)
        executions = []
        for call in scheduled:
            started = time.monotonic()
            execution = self._execute_one(call, context)
            executions.append(self._finish(execution, started))
        return self._append_remainder(executions, remainder)

    async def aexecute(
        self, calls: list[ToolCall], context: ToolContext, *, concurrent_reads: bool = False,
    ) -> list[ToolExecution]:
        scheduled, remainder = self._prepare_batch(calls, context)

        async def execute_one(call: ToolCall) -> ToolExecution:
            started = time.monotonic()
            execution = await self._aexecute_one(call, context)
            return self._finish(execution, started)

        # Parallel batches are opt-in and limited to registered reads.
        if concurrent_reads and len(scheduled) > 1 and all(
            (spec := self.registry.get(call.name)) and spec.risk == "read" for call in scheduled
        ):
            capacity = self._pool.capacity if self._pool is not None else self.settings.tool_max_concurrent_calls
            slots = asyncio.Semaphore(capacity)

            async def execute_read(call: ToolCall) -> ToolExecution:
                async with slots:
                    return await execute_one(call)

            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(execute_read(call)) for call in scheduled]
            executions = [task.result() for task in tasks]
        else:
            executions = [await execute_one(call) for call in scheduled]
        return self._append_remainder(executions, remainder)

    def _prepare_batch(self, calls: list[ToolCall], context: ToolContext):
        context.budget = context.budget or CURRENT_TOOL_BUDGET.get() or ToolBudget(
            self.settings.tool_budget_seconds, self.settings.tool_max_invocations)
        scheduled = []
        seen = set()
        for call in calls:
            key = (call.name, json.dumps(call.arguments, sort_keys=True, default=str))
            if key in seen:
                continue
            seen.add(key)
            if len(scheduled) >= self.max_calls:
                return scheduled, call
            scheduled.append(call)
        return scheduled, None

    def _append_remainder(self, executions, remainder):
        if remainder is not None:
            execution = ToolExecution(remainder, "limit_exceeded", error="tool call limit exceeded",
                                      error_code="TOOL_CALL_LIMIT")
            self._record(execution)
            executions.append(execution)
        return executions

    def _finish(self, execution: ToolExecution, started: float) -> ToolExecution:
        execution = replace(execution, elapsed_ms=(time.monotonic() - started) * 1000)
        self._record(execution)
        return execution

    def _record(self, execution):
        # Unregistered names never become attacker-controlled metric label values.
        name = execution.call.name if self.registry.get(execution.call.name) else "unknown"
        TOOL_EXECUTIONS.labels(tool=name, status=execution.status).inc()
        TOOL_DURATION.labels(tool=name, status=execution.status).observe(execution.elapsed_ms / 1000)

    def _prepare_one(self, call: ToolCall, context: ToolContext):
        spec = self.registry.get(call.name)
        if spec is None:
            return ToolExecution(call, "unknown_tool", error="tool is not registered", error_code="TOOL_UNKNOWN")
        if call.name not in context.allowed_tool_names:
            return ToolExecution(call, "rejected", error="tool is outside the current execution scope",
                                 error_code="TOOL_SCOPE_DENIED")
        if spec.risk != "read" and (
            not context.operation_id
            or context.approved_call is None
            or context.approved_call.name != call.name
            or context.approved_call.arguments != call.arguments
        ):
            return ToolExecution(call, "rejected", error="exact write call requires human approval",
                                 error_code="TOOL_APPROVAL_REQUIRED")
        if spec.requires_authorization and not context.authorization.strip():
            return ToolExecution(call, "missing_authorization", error="authorization is required",
                                 error_code="TOOL_AUTH_REQUIRED")
        try:
            arguments = spec.args_schema.model_validate(call.arguments)
        except ValidationError:
            return ToolExecution(call, "invalid_arguments", error="arguments do not match the tool schema",
                                 error_code="TOOL_ARGUMENTS_INVALID")
        values = arguments.model_dump()
        for field, expected in context.argument_constraints.get(call.name, {}).items():
            if field not in values or values[field] != expected:
                return ToolExecution(call, "rejected", error="arguments differ from the trusted execution scope",
                                     error_code="TOOL_ARGUMENT_SCOPE_DENIED")

        return spec, arguments

    def _attempt_count(self, spec):
        # A write is never automatically retried, even if a tool policy requests it.
        attempts = 1 if spec.risk != "read" else min(
            spec.max_attempts or self.settings.tool_read_max_attempts,
            self.settings.tool_read_max_attempts, 3)
        if attempts <= 0:
            raise ValueError("tool attempts must be positive")
        return attempts

    def _retry_delay(self, attempt: int) -> float:
        return self.settings.tool_retry_backoff_seconds * (2 ** (attempt - 1)) * random.uniform(0.8, 1.2)

    @staticmethod
    def _retry_budget_exhausted(execution: ToolExecution) -> ToolExecution:
        return replace(execution, status="budget_exceeded", error="tool time budget exhausted",
                       error_code="TOOL_BUDGET_EXCEEDED", retryable=False)

    @staticmethod
    def _has_fallback(spec, execution: ToolExecution) -> bool:
        transient_failure = execution.status in {"failed", "timeout", "busy"} or execution.retryable
        return spec.risk == "read" and spec.fallback is not None and transient_failure

    @traceable(name="tool.execute", run_type="tool", process_inputs=trace_inputs, process_outputs=redact)
    def _execute_one(self, call: ToolCall, context: ToolContext) -> ToolExecution:
        prepared = self._prepare_one(call, context)
        if isinstance(prepared, ToolExecution):
            return prepared
        spec, arguments = prepared
        attempts = self._attempt_count(spec)
        for attempt in range(1, attempts + 1):
            execution = self._invoke(call, context, spec, arguments, spec.handler)
            execution = replace(execution, attempts=attempt if execution.attempts else attempt - 1)
            if not execution.retryable or attempt == attempts:
                break
            delay = self._retry_delay(attempt)
            if context.budget.remaining() <= delay:
                execution = self._retry_budget_exhausted(execution)
                break
            TOOL_RETRIES.labels(tool=call.name, reason=execution.error_code or "TOOL_TRANSIENT").inc()
            if delay:
                time.sleep(delay)

        # Fallback is application-registered, read-only, and consumes the SAME budget.
        if self._has_fallback(spec, execution):
            fallback = self._invoke(call, context, spec, arguments, spec.fallback)
            if fallback.succeeded:
                return replace(fallback, attempts=execution.attempts + fallback.attempts, used_fallback=True)
        return execution

    @traceable(name="tool.execute", run_type="tool", process_inputs=trace_inputs, process_outputs=redact)
    async def _aexecute_one(self, call: ToolCall, context: ToolContext) -> ToolExecution:
        prepared = self._prepare_one(call, context)
        if isinstance(prepared, ToolExecution):
            return prepared
        spec, arguments = prepared
        attempts = self._attempt_count(spec)
        for attempt in range(1, attempts + 1):
            execution = await self._ainvoke(call, context, spec, arguments, spec.handler, spec.async_handler)
            execution = replace(execution, attempts=attempt if execution.attempts else attempt - 1)
            if not execution.retryable or attempt == attempts:
                break
            delay = self._retry_delay(attempt)
            if context.budget.remaining() <= delay:
                execution = self._retry_budget_exhausted(execution)
                break
            TOOL_RETRIES.labels(tool=call.name, reason=execution.error_code or "TOOL_TRANSIENT").inc()
            if delay:
                await asyncio.sleep(delay)

        if self._has_fallback(spec, execution):
            fallback = await self._ainvoke(call, context, spec, arguments, spec.fallback)
            if fallback.succeeded:
                return replace(fallback, attempts=execution.attempts + fallback.attempts, used_fallback=True)
        return execution

    def _deadline(self, context, spec):
        context.budget.claim()
        timeout = min(self.settings.tool_timeout_seconds,
                      spec.timeout_seconds or self.settings.tool_timeout_seconds,
                      context.budget.remaining())
        if timeout <= 0:
            raise ToolBudgetExceeded("tool time budget exhausted")
        deadline = time.monotonic() + timeout
        inherited_deadline = CURRENT_TOOL_DEADLINE.get()
        return min(deadline, inherited_deadline) if inherited_deadline is not None else deadline

    def _invoke(self, call, context, spec, arguments, handler):
        try:
            deadline = self._deadline(context, spec)
        except ToolBudgetExceeded:
            return ToolExecution(call, "budget_exceeded", error="tool time or attempt budget exhausted",
                                 error_code="TOOL_BUDGET_EXCEEDED")
        inherited = copy_context()

        def run():
            def invoke():
                budget_token = CURRENT_TOOL_BUDGET.set(context.budget)
                try:
                    with tool_deadline(deadline):
                        if time.monotonic() >= deadline:
                            raise ToolBudgetExceeded("deadline expired before handler start")
                        return handler(arguments, context)
                finally:
                    CURRENT_TOOL_BUDGET.reset(budget_token)
            return inherited.run(invoke)

        pool = self._pool or get_tool_pool(self.settings.tool_max_concurrent_calls)
        try:
            future = pool.submit(run, context.operation_id if spec.risk != "read" else "")
        except ToolAlreadyRunning:
            return ToolExecution(call, "uncertain", error="original write is still running; recover the same operation",
                                 error_code="TOOL_WRITE_IN_FLIGHT")
        except ToolCapacityExceeded:
            return ToolExecution(call, "busy", error="tool concurrency capacity exceeded",
                                 error_code="TOOL_CAPACITY_EXCEEDED", attempts=1, retryable=spec.risk == "read")
        except RuntimeError:
            return ToolExecution(call, "busy", error="tool runtime is shutting down",
                                 error_code="TOOL_RUNTIME_CLOSED")
        try:
            result = future.result(timeout=max(0.0, deadline - time.monotonic()))
        except FutureTimeoutError:
            # Future.result timeout cannot stop a running Python thread. Keep its slot
            # and operation guard until completion; never launch a overlapping retry.
            if future.cancelled() or not future.done() or not isinstance(future.exception(), TimeoutError):
                future.cancel()
                return ToolExecution(call, "uncertain" if spec.risk != "read" else "timeout",
                    error="tool timed out; the underlying call may still be running",
                    error_code="TOOL_TIMEOUT", attempts=1)
            return ToolExecution(call, "uncertain" if spec.risk != "read" else "timeout",
                error="tool transport timed out", error_code="TOOL_TIMEOUT", attempts=1,
                retryable=spec.risk == "read")
        except httpx.TimeoutException:
            return ToolExecution(call, "uncertain" if spec.risk != "read" else "timeout",
                error="tool transport timed out", error_code="TOOL_TIMEOUT", attempts=1,
                retryable=spec.risk == "read")
        except httpx.TransportError:
            return ToolExecution(call, "uncertain" if spec.risk != "read" else "failed",
                error="tool network request failed", error_code="TOOL_NETWORK_ERROR", attempts=1,
                retryable=spec.risk == "read")
        except ToolBudgetExceeded:
            return ToolExecution(call, "budget_exceeded", error="tool deadline expired before submission",
                                 error_code="TOOL_BUDGET_EXCEEDED", attempts=1)
        except PermissionError:
            return ToolExecution(call, "missing_authorization", error="tool access denied",
                                 error_code="TOOL_AUTH_DENIED", attempts=1)
        except Exception as exc:
            logger.warning("tool_handler_failed tool=%s error=%s", call.name, type(exc).__name__)
            return ToolExecution(call, "uncertain" if spec.risk != "read" else "failed",
                error="tool handler failed", error_code="TOOL_HANDLER_FAILED", attempts=1)

        return self._completed(call, spec, result)

    async def _ainvoke(self, call, context, spec, arguments, handler, async_handler=None):
        try:
            deadline = self._deadline(context, spec)
        except ToolBudgetExceeded:
            return ToolExecution(call, "budget_exceeded", error="tool time or attempt budget exhausted",
                                 error_code="TOOL_BUDGET_EXCEEDED")
        pool = self._pool or get_tool_pool(self.settings.tool_max_concurrent_calls)
        is_read = spec.risk == "read"
        operation_id = "" if is_read else context.operation_id
        blocking = spec.blocking and async_handler is None
        token = CURRENT_TOOL_BUDGET.set(context.budget)
        timeout = asyncio.timeout(max(0.0, deadline - time.monotonic()))
        try:
            with tool_deadline(deadline):
                async with timeout:
                    if blocking:
                        def run():
                            if time.monotonic() >= deadline:
                                raise ToolBudgetExceeded("deadline expired before handler start")
                            return handler(arguments, context)

                        result = await asyncio.wrap_future(pool.submit(run, operation_id))
                    else:
                        with pool.reserve(operation_id):
                            if time.monotonic() >= deadline:
                                raise ToolBudgetExceeded("deadline expired before handler start")
                            result = await async_handler(arguments, context) if async_handler else handler(arguments, context)
        except ToolAlreadyRunning:
            return ToolExecution(call, "uncertain", error="original write is still running; recover the same operation",
                                 error_code="TOOL_WRITE_IN_FLIGHT")
        except ToolCapacityExceeded:
            return ToolExecution(call, "busy", error="tool concurrency capacity exceeded",
                                 error_code="TOOL_CAPACITY_EXCEEDED", attempts=1, retryable=is_read)
        except ToolRuntimeClosed:
            return ToolExecution(call, "busy", error="tool runtime is shutting down", error_code="TOOL_RUNTIME_CLOSED")
        except (httpx.TimeoutException, TimeoutError):
            soft_timeout = blocking and timeout.expired()
            return ToolExecution(call, "timeout" if is_read else "uncertain",
                                 error="tool timed out; the underlying call may still be running" if soft_timeout
                                 else "tool timed out", error_code="TOOL_TIMEOUT", attempts=1,
                                 retryable=is_read and not soft_timeout)
        except httpx.TransportError:
            return ToolExecution(call, "failed" if is_read else "uncertain", error="tool network request failed",
                                 error_code="TOOL_NETWORK_ERROR", attempts=1, retryable=is_read)
        except ToolBudgetExceeded:
            return ToolExecution(call, "budget_exceeded", error="tool deadline expired before submission",
                                 error_code="TOOL_BUDGET_EXCEEDED", attempts=1)
        except PermissionError:
            return ToolExecution(call, "missing_authorization", error="tool access denied",
                                 error_code="TOOL_AUTH_DENIED", attempts=1)
        except Exception as exc:
            logger.warning("tool_handler_failed tool=%s error=%s", call.name, type(exc).__name__)
            return ToolExecution(call, "failed" if is_read else "uncertain", error="tool handler failed",
                                 error_code="TOOL_HANDLER_FAILED", attempts=1)
        finally:
            CURRENT_TOOL_BUDGET.reset(token)
        if timeout.expired() or time.monotonic() >= deadline:
            return ToolExecution(call, "timeout" if is_read else "uncertain", error="tool deadline exceeded",
                                 error_code="TOOL_TIMEOUT", attempts=1)
        return self._completed(call, spec, result)

    @staticmethod
    def _completed(call, spec, result) -> ToolExecution:
        retryable = spec.risk == "read" and bool(getattr(result, "retryable", False))
        return ToolExecution(call, "success", result=result, attempts=1, retryable=retryable,
                             error_code=str(getattr(result, "error_code", "")))
