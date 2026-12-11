from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from concurrent.futures import FIRST_COMPLETED, Future, wait
from dataclasses import dataclass, field
from functools import partial
from threading import Lock
from time import monotonic, sleep

import httpx
from langsmith import traceable
from openai import APIConnectionError, APIStatusError
from starlette.exceptions import HTTPException

from app.core.async_runtime import run_blocking
from app.core.langsmith import redact, trace_inputs

from app.memory.entities import displayed_entity_groups
from app.orchestration.models import (
    AgentTask,
    ExecutionPlan,
    TaskArtifact,
    TaskResult,
    TRADE_WORKFLOW_CAPABILITIES,
)
from app.orchestration.registry import CAPABILITY_REGISTRY, CapabilitySpec
from app.tools.budget import tool_deadline
from app.tools.runtime import ToolAlreadyRunning, ToolCapacityExceeded, get_tool_pool

logger = logging.getLogger("food_agent.orchestration.executor")
RETRY_BACKOFF_SECONDS = 0.1
RETRYABLE_HTTP_STATUSES = {408, 429, 500, 502, 503, 504}


def _is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_HTTP_STATUSES
    if isinstance(exc, (HTTPException, APIStatusError)):
        return exc.status_code in RETRYABLE_HTTP_STATUSES
    return isinstance(exc, (ConnectionError, TimeoutError, httpx.NetworkError,
                            httpx.TimeoutException, httpx.RemoteProtocolError, APIConnectionError))


def _failed_task(task: AgentTask, error: str, *, attempts: int = 0) -> TaskResult:
    return TaskResult(task_id=task.id, agent=task.agent, status="failed", attempts=attempts, error=error)


@dataclass
class _TaskBudget:
    deadline: float
    attempts: int = 0
    lock: Lock = field(default_factory=Lock)

    def start_attempt(self) -> bool:
        with self.lock:
            if monotonic() >= self.deadline:
                return False
            self.attempts += 1
            return True

    def timeout_result(self, task: AgentTask) -> TaskResult:
        with self.lock:
            return _failed_task(task, f"task timed out after {task.timeout_seconds:g}s", attempts=self.attempts)


class ReadTaskExecutor:
    """Execute read workers; the persistent StateGraph owns scheduling and replans."""
    def __init__(
        self,
        *,
        registry: Mapping[str, CapabilitySpec] | None = None,
        max_parallel_tasks: int = 3,
    ) -> None:
        self.registry = registry if registry is not None else CAPABILITY_REGISTRY
        self.max_parallel_tasks = max(1, max_parallel_tasks)
        self._async_slots = asyncio.Semaphore(self.max_parallel_tasks)
        self._async_workers: dict[tuple[str, str], asyncio.Task] = {}

    async def aexecute_wave(
        self, tasks: list[AgentTask], completed: dict[str, TaskResult], *, authorization: str,
        session_history: list[object], memory_context_by_task: Mapping[str, dict],
        user_message: str = "", split_recommendations: bool = False, run_id: str = "",
    ) -> dict[str, TaskResult]:
        results = await asyncio.gather(*(
            self._await_task(task, completed, authorization, session_history,
                             memory_context_by_task.get(task.id, {}), user_message,
                             split_recommendations, run_id)
            for task in tasks
        ))
        return {result.task_id: result for result in results}

    async def _await_task(self, task, completed, authorization, session_history, memory_context,
                          user_message, split_recommendations, run_id):
        spec = self.registry.get(task.capability)
        if spec is None or spec.agent != task.agent:
            return _failed_task(task, "unregistered task capability")
        if spec.execution != "read" or task.capability in TRADE_WORKFLOW_CAPABILITIES:
            return _failed_task(task, "controlled workflows cannot use the read executor")
        key = (run_id, task.id) if run_id else ("", str(id(asyncio.current_task())))
        if key in self._async_workers and not self._async_workers[key].done():
            return _failed_task(task, "previous task attempt is still running")
        budget = _TaskBudget(monotonic() + task.timeout_seconds)
        worker = asyncio.create_task(self._aexecute_task(
            task, spec, completed, authorization, session_history, memory_context,
            budget, user_message, split_recommendations, run_id,
        ), name=f"dag-read:{task.id}")
        self._async_workers[key] = worker
        worker.add_done_callback(partial(self._forget_worker, key))
        try:
            done, _ = await asyncio.wait({worker}, timeout=max(0, budget.deadline - monotonic()))
            if done:
                return worker.result()
            worker.cancel()
            return budget.timeout_result(task)
        except asyncio.CancelledError:
            worker.cancel()
            raise
        except Exception as exc:
            return _failed_task(task, type(exc).__name__, attempts=budget.attempts)

    def _forget_worker(self, key, worker):
        if self._async_workers.get(key) is worker:
            self._async_workers.pop(key)
        if not worker.cancelled():
            worker.exception()

    async def aclose(self):
        active = tuple(self._async_workers.values())
        for worker in active:
            worker.cancel()
        await asyncio.gather(*active, return_exceptions=True)

    @traceable(name="agent.task", process_inputs=trace_inputs, process_outputs=redact)
    async def _aexecute_task(self, task, spec, completed, authorization, session_history,
                             memory_context, budget, user_message, split_recommendations, run_id):
        state = _worker_state(task, completed, authorization, session_history, memory_context,
                              user_message, split_recommendations)
        async with self._async_slots:
            while budget.start_attempt():
                attempt = budget.attempts
                try:
                    with tool_deadline(budget.deadline):
                        if spec.ahandler is not None:
                            payload = await spec.ahandler(state)
                        else:
                            payload = await run_blocking(spec.handler, state, namespace="agent", workers=self.max_parallel_tasks,
                                                         operation_id=f"{run_id}:{task.id}" if run_id else "")
                    if monotonic() >= budget.deadline:
                        return budget.timeout_result(task)
                    return _succeeded_task(task, payload, attempt)
                except Exception as exc:
                    if monotonic() >= budget.deadline:
                        return budget.timeout_result(task)
                    retryable = _is_transient_error(exc)
                    _log_task_failure(task, attempt, retryable, exc)
                    if not retryable or attempt == task.max_attempts:
                        return _failed_task(task, type(exc).__name__, attempts=attempt)
                    delay = RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1)
                    if monotonic() + delay >= budget.deadline:
                        return budget.timeout_result(task)
                    await asyncio.sleep(delay)
        return budget.timeout_result(task)

    def execute_wave(
        self,
        tasks: list[AgentTask],
        completed: dict[str, TaskResult],
        *,
        authorization: str,
        session_history: list[object],
        memory_context_by_task: Mapping[str, dict],
        user_message: str = "",
        split_recommendations: bool = False,
        run_id: str = "",
    ) -> dict[str, TaskResult]:
        pool = get_tool_pool(self.max_parallel_tasks, namespace="agent")
        pending: dict[Future[TaskResult], tuple[AgentTask, _TaskBudget]] = {}
        wave_results: dict[str, TaskResult] = {}
        for task in tasks:
            spec = self.registry.get(task.capability)
            if spec is None or spec.agent != task.agent:
                wave_results[task.id] = _failed_task(task, "unregistered task capability")
                continue
            if spec.execution != "read" or task.capability in TRADE_WORKFLOW_CAPABILITIES:
                wave_results[task.id] = _failed_task(task, "controlled workflows cannot use the read executor")
                continue
            budget = _TaskBudget(monotonic() + task.timeout_seconds)
            run_task = partial(self._execute_task, task, spec, completed, authorization, session_history,
                               memory_context_by_task.get(task.id, {}), budget, user_message, split_recommendations)
            try:
                # The same logical task cannot overlap its own timed-out worker after Replan.
                future = pool.submit(run_task, f"{run_id}:{task.id}") if run_id else pool.submit(run_task)
            except ToolAlreadyRunning:
                wave_results[task.id] = _failed_task(task, "previous task attempt is still running")
                continue
            except ToolCapacityExceeded:
                wave_results[task.id] = _failed_task(task, "agent worker capacity exceeded")
                continue
            except RuntimeError:
                wave_results[task.id] = _failed_task(task, "agent worker unavailable")
                continue
            pending[future] = task, budget

        while pending:
            now = monotonic()
            expired = [
                future
                for future, (_, budget) in pending.items()
                if budget.deadline <= now and not future.done()
            ]
            for future in expired:
                task, budget = pending.pop(future)
                future.cancel()
                wave_results[task.id] = budget.timeout_result(task)
            if not pending:
                break

            next_deadline = min(budget.deadline for _, budget in pending.values())
            done, _ = wait(
                pending,
                timeout=max(0.0, next_deadline - monotonic()),
                return_when=FIRST_COMPLETED,
            )
            for future in done:
                task, budget = pending.pop(future)
                try:
                    wave_results[task.id] = future.result()
                except Exception as exc:  # noqa: BLE001 - isolate worker failures
                    wave_results[task.id] = _failed_task(task, type(exc).__name__, attempts=budget.attempts)
        return wave_results

    @traceable(name="agent.task", process_inputs=trace_inputs, process_outputs=redact)
    def _execute_task(
        self,
        task: AgentTask,
        spec: CapabilitySpec,
        completed: dict[str, TaskResult],
        authorization: str,
        session_history: list[object],
        memory_context: dict,
        budget: _TaskBudget,
        user_message: str = "",
        split_recommendations: bool = False,
    ) -> TaskResult:
        state = _worker_state(task, completed, authorization, session_history, memory_context,
                              user_message, split_recommendations)
        while budget.start_attempt():
            attempt = budget.attempts
            try:
                with tool_deadline(budget.deadline):
                    payload = spec.handler(state)
                if monotonic() >= budget.deadline:
                    return budget.timeout_result(task)
                result = _succeeded_task(task, payload, attempt)
            except Exception as exc:  # noqa: BLE001 - classify failures at the registered worker boundary
                if monotonic() >= budget.deadline:
                    return budget.timeout_result(task)
                retryable = _is_transient_error(exc)
                _log_task_failure(task, attempt, retryable, exc)
                if not retryable or attempt == task.max_attempts:
                    return _failed_task(task, type(exc).__name__, attempts=attempt)
                delay = RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1)
                if monotonic() + delay >= budget.deadline:
                    return budget.timeout_result(task)
                sleep(delay)
            else:
                return result if monotonic() < budget.deadline else budget.timeout_result(task)
        return budget.timeout_result(task)


def _worker_state(task, completed, authorization, session_history, memory_context, user_message, split_recommendations):
    return {
        "message": task.objective, "user_message": user_message, "split_recommendations": split_recommendations,
        "memory_context": memory_context, "authorization": authorization, "session_history": session_history,
        "trade_intent": task.trade_intent.model_dump() if task.trade_intent else {},
        "upstream_artifacts": {dependency: completed[dependency].artifact.model_dump(mode="json")
                               for dependency in task.depends_on if dependency in completed},
    }


def _succeeded_task(task, payload, attempt):
    payload = {**payload, "entity_groups": [g.model_dump() for g in displayed_entity_groups(payload, task.id)]}
    return TaskResult(task_id=task.id, agent=task.agent, status="succeeded", attempts=attempt,
                      payload=payload, artifact=TaskArtifact.from_payload(payload))


def _log_task_failure(task, attempt, retryable, exc):
    logger.warning("agent_task_failed task_id=%s agent=%s attempt=%s retryable=%s error=%s",
                   task.id, task.agent, attempt, retryable, type(exc).__name__)


def _validate_completed_tasks_unchanged(
    previous: ExecutionPlan,
    revised: ExecutionPlan,
    results: dict[str, TaskResult],
) -> None:
    previous_tasks = {task.id: task for task in previous.tasks}
    revised_tasks = {task.id: task for task in revised.tasks}
    for task_id, result in results.items():
        if result.status != "succeeded":
            continue
        if task_id not in revised_tasks or revised_tasks[task_id] != previous_tasks[task_id]:
            raise ValueError("replan cannot modify a completed task")


def _execution_status(
    plan: ExecutionPlan,
    results: list[TaskResult],
) -> str:
    if any(result.status == "waiting_input" for result in results):
        return "waiting_input"
    if any(result.status == "waiting_external" for result in results):
        return "waiting_external"
    failed_required = {
        task.id
        for task in plan.tasks
        if task.required
        and any(
            result.task_id == task.id and result.status != "succeeded"
            for result in results
        )
    }
    succeeded = any(result.status == "succeeded" for result in results)
    if failed_required:
        return "partial" if succeeded else "failed"
    return "completed"
