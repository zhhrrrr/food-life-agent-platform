"""Persistent control graph around a bounded DAG and confirmed Trade children."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TypedDict

from fastapi import HTTPException
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from app.core.async_runtime import io_call, method_io, run_async_flow, run_sync_flow
from app.memory.conversation import select_conversation
from app.memory.entities import LABELS, explicit_ids
from app.memory.long_term_memory import LongTermMemoryService, requests_history
from app.memory.session_memory import SessionTurn
from app.orchestration.composer import compose_execution_result
from app.orchestration.executor import (
    ReadTaskExecutor,
    _execution_status,
    _failed_task,
    _validate_completed_tasks_unchanged,
)
from app.orchestration.models import DagExecutionResult, ExecutionPlan, TaskResult, TRADE_WORKFLOW_CAPABILITIES
from app.orchestration.validator import PlanValidationError, validate_plan, validate_replan
from app.trade.product_intent import parse_product_slots, split_review_content

logger = logging.getLogger("food_agent.orchestration.graph")


class FoodAgentState(TypedDict, total=False):
    user_id: str
    session_id: str
    run_id: str
    message: str
    session_history: list
    plan: dict
    results: dict
    resolved_intents: dict
    user_profile: dict
    task_memory_context: dict
    waiting: dict
    phase: str
    replan_count: int
    replan_attempts: int
    last_request_id: str
    output: dict
    resolved_entities: dict
    reference_source: str
    context_expansion_reason: str
    planning_message: str


class FoodAgentRuntime(TypedDict):
    authorization: str
    request_id: str
    lease_check: Callable[[], None]
    paused: Callable[[], bool]
    emit: Callable[[str, dict], None]


def execution_view(state: dict) -> dict:
    plan = ExecutionPlan.model_validate(state["plan"])
    results = [TaskResult.model_validate(state["results"][t.id]) if t.id in state.get("results", {})
               else TaskResult(task_id=t.id, agent=t.agent, status="pending") for t in plan.tasks]
    execution = DagExecutionResult(plan=plan, task_results=results, status=_execution_status(plan, results),
                                   replan_count=state.get("replan_count", 0))
    return compose_execution_result(execution)


def _session_history(state: dict) -> list[SessionTurn]:
    return [item if isinstance(item, SessionTurn) else SessionTurn.model_validate(item)
            for item in state.get("session_history", [])]


def _skip_blocked_tasks(plan: ExecutionPlan, results: dict[str, TaskResult]) -> None:
    blocked = {task_id for task_id, result in results.items() if result.status in {"failed", "skipped"}}
    remaining = [task for task in plan.tasks if task.id not in results]
    while blocked:
        skipped = [task for task in remaining if blocked.intersection(task.depends_on)]
        blocked = {task.id for task in skipped}
        for task in skipped:
            results[task.id] = TaskResult(task_id=task.id, agent=task.agent, status="skipped",
                                          error="required upstream task did not succeed")
        remaining = [task for task in remaining if task.id not in blocked]


def build_food_graph(settings, checkpointer, *, planner, registry, adapter, asynchronous=False, executor=None):
    executor = executor or ReadTaskExecutor(registry=registry, max_parallel_tasks=settings.orchestration_max_parallel_tasks)
    memory = LongTermMemoryService(settings)

    def notify(context, name, *args):
        callback = context[name]
        return io_call(callback, callback if asynchronous else None, *args)

    def is_read(task):
        return task.capability not in TRADE_WORKFLOW_CAPABILITIES and registry[task.capability].execution == "read"

    def plan_node(state, runtime: Runtime[FoodAgentRuntime]):
        message = state["message"]
        product = parse_product_slots(message)
        command, review_content = split_review_content(message) if product and product["action"] == "review_order" else (message, "")
        message = command
        selection = select_conversation(message, _session_history(state))
        while selection.clarification:
            reply = interrupt({"type": "reference", "message": selection.clarification})
            message = command + "\n补充：" + reply.get("message", "")
            selection = select_conversation(message, _session_history(state))
        planning_message = selection.resolve_message(message) + review_content
        profile = yield method_io(memory, "load_profile", state["user_id"], runtime.context["authorization"])
        planning_context = {"profile": profile} if profile else {}
        plan = yield method_io(planner, "plan", planning_message, history=selection.history, **planning_context)
        plan = plan.model_copy(update={"run_id": state["run_id"]})
        tasks = []
        for task in plan.tasks:
            objective = task.objective
            intent = task.trade_intent
            applicable = {k: v for k, v in selection.resolved.items()
                          if (task.agent == "trade" and task.capability != "trade.product") or (k in {"shop", "package"} and task.agent == "recommend")
                          or (k == "order" and task.agent == "support")}
            for kind, identifier in applicable.items():
                # Planner output is not allowed to replace a resolved user object.
                task_ids = explicit_ids(objective)
                if kind in task_ids and task_ids[kind] != identifier:
                    objective = planning_message
                if kind not in explicit_ids(objective):
                    objective += f"\n{LABELS[kind]}ID：{identifier}"
                field = kind + "_id"
                if intent is not None and field in type(intent).model_fields:
                    intent = intent.model_copy(update={field: identifier if kind == "team" else int(identifier)})
            tasks.append(task.model_copy(update={"objective": objective, "trade_intent": intent}))
        plan = plan.model_copy(update={"tasks": tasks})
        validate_plan(plan, max_tasks=settings.orchestration_max_tasks, max_depth=settings.orchestration_max_depth)
        if any(not is_read(task) for task in plan.tasks) and not runtime.context["authorization"]:
            raise HTTPException(401, "交易操作需要登录。")
        yield notify(runtime.context, "emit", "plan_ready", {"tasks": [{"id": t.id, "agent": t.agent, "capability": t.capability, "depends_on": t.depends_on} for t in plan.tasks]})
        return {"plan": plan.model_dump(), "results": {}, "resolved_intents": {}, "replan_count": 0, "replan_attempts": 0,
                "user_profile": profile, "waiting": {}, "phase": "more",
                "session_history": [t.model_dump() for t in selection.history],
                "resolved_entities": selection.resolved, "reference_source": selection.source_turn_id,
                "context_expansion_reason": selection.expansion_reason, "planning_message": planning_message}

    def memory_node(state, runtime: Runtime[FoodAgentRuntime]):
        plan = ExecutionPlan.model_validate(state["plan"])
        user_id, authorization = state["user_id"], runtime.context["authorization"]
        profile = state.get("user_profile")
        if profile is None:  # Runs checkpointed before profiles were loaded at planning time.
            profile = yield method_io(memory, "load_profile", user_id, authorization)
        completed = state.get("results", {})
        history_requested = requests_history(state.get("planning_message", state["message"]))
        contexts = {}
        for task in plan.tasks:
            if task.id in completed or not is_read(task):
                continue
            context = yield method_io(memory, "context_for_task", task.agent, task.objective, user_id,
                                      authorization, profile=profile, historical_request=history_requested and (
                                          len(plan.tasks) == 1 or requests_history(task.objective)))
            if context:
                contexts[task.id] = context
        return {"user_profile": profile, "task_memory_context": contexts}

    def schedule(state, runtime: Runtime[FoodAgentRuntime]):
        ctx = runtime.context
        yield notify(ctx, "lease_check")
        if (yield notify(ctx, "paused")):
            return {"waiting": {"type": "paused", "message": "协作任务已暂停，可恢复原运行。"}, "phase": "wait"}
        if "task_memory_context" not in state:
            return {"phase": "memory"}
        plan = ExecutionPlan.model_validate(state["plan"])
        results = {k: TaskResult.model_validate(v) for k, v in state.get("results", {}).items()}
        _skip_blocked_tasks(plan, results)
        ready = [t for t in plan.tasks if t.id not in results and all(d in results and results[d].status == "succeeded" for d in t.depends_on)]
        reads = [t for t in ready if is_read(t)]
        waiting, prepared, wave = None, [], {}
        for task in reads:
            if len(prepared) + len(wave) >= settings.orchestration_max_parallel_tasks:
                break
            if task.capability == "trade.advise":
                try:
                    task, selection = adapter.prepare(task, results, state.get("resolved_intents", {}))
                except (ValueError, HTTPException) as exc:
                    error = f"invalid read task inputs: {exc.detail if isinstance(exc, HTTPException) else type(exc).__name__}"
                    wave[task.id] = _failed_task(task, error)
                    continue
                if selection:
                    waiting = waiting or selection
                    continue
            prepared.append(task)
        if prepared:
            for task in prepared:
                yield notify(ctx, "emit", "task_started", {"task_id": task.id, "agent": task.agent})
            wave.update((yield method_io(executor, "execute_wave", prepared, results, authorization=ctx["authorization"],
                    session_history=_session_history(state), memory_context_by_task=state["task_memory_context"],
                    user_message=state.get("planning_message", state["message"]),
                    split_recommendations=sum(task.agent == "recommend" for task in plan.tasks) > 1,
                    run_id=state["run_id"])))
        if wave:
            results.update(wave)
            for result in wave.values():
                yield notify(ctx, "emit", "task_finished", {"task_id": result.task_id, "status": result.status})
            return {"results": {k: v.model_dump() for k, v in results.items()}, "phase": "more", "waiting": {}}
        if waiting:
            return {"results": {k: v.model_dump() for k, v in results.items()}, "waiting": waiting, "phase": "wait"}
        workflows = [t for t in ready if not is_read(t)]
        if workflows:
            task, selection = adapter.prepare(workflows[0], results, state.get("resolved_intents", {}))
            if selection:
                return {"results": {k: v.model_dump() for k, v in results.items()}, "waiting": selection, "phase": "wait"}
            yield notify(ctx, "lease_check")
            child = yield method_io(adapter, "start", task, user_id=state["user_id"], authorization=ctx["authorization"], session_id=state["session_id"], run_id=state["run_id"])
            results[task.id] = adapter.result(task, child)
            yield notify(ctx, "emit", "trade_state", {"task_id": task.id, "status": child["status"]})
            return {"results": {k: v.model_dump() for k, v in results.items()}, "phase": "more", "waiting": {}}
        pending = next((r for r in results.values() if r.status in {"waiting_input", "waiting_external"}), None)
        if pending:
            child = pending.payload["trade"]
            return {"results": {k: v.model_dump() for k, v in results.items()}, "waiting": {"type": "trade", "task_id": pending.task_id,
                    "trade": child, "message": child["response"]}, "phase": "wait"}
        settled = {"results": {k: v.model_dump() for k, v in results.items()}, "waiting": {}}
        attempts = state.get("replan_attempts", state.get("replan_count", 0))
        required_failure = any(task.required and task.id in results and results[task.id].status == "failed"
                               for task in plan.tasks)
        if required_failure and attempts < settings.orchestration_max_replans and all(is_read(t) for t in plan.tasks):
            return {**settled, "replan_attempts": attempts + 1, "phase": "replan"}
        return {**settled, "phase": "end"}

    def replan_node(state, runtime: Runtime[FoodAgentRuntime]):
        ctx = runtime.context
        yield notify(ctx, "lease_check")
        plan = ExecutionPlan.model_validate(state["plan"])
        results = {k: TaskResult.model_validate(v) for k, v in state["results"].items()}
        try:
            revised = yield method_io(planner, "replan", plan, list(results.values()))
            if revised is None:
                return {"phase": "end"}
            revised = ExecutionPlan.model_validate(revised.model_dump())
            validate_replan(plan, revised)
            validate_plan(revised, max_tasks=settings.orchestration_max_tasks,
                          max_depth=settings.orchestration_max_depth)
            if any(not is_read(task) for task in revised.tasks):
                raise PlanValidationError("read-only recovery cannot add a transaction")
            _validate_completed_tasks_unchanged(plan, revised, results)
        except Exception as exc:  # noqa: BLE001 - recovery must preserve settled results on failure
            logger.warning("agent_replan_rejected revision=%s error=%s", plan.revision + 1, type(exc).__name__)
            yield notify(ctx, "emit", "replan_rejected", {"revision": plan.revision + 1})
            return {"phase": "end"}
        yield notify(ctx, "lease_check")
        yield notify(ctx, "emit", "replanned", {"revision": revised.revision})
        return {"plan": revised.model_dump(),
                "results": {k: v.model_dump() for k, v in results.items() if v.status == "succeeded"},
                "replan_count": state.get("replan_count", 0) + 1, "phase": "memory"}

    def wait_node(state, runtime: Runtime[FoodAgentRuntime]):
        waiting = state["waiting"]
        reply = interrupt(waiting)
        resumed = {"last_request_id": runtime.context["request_id"], "waiting": {}, "phase": "more"}
        if waiting["type"] == "paused":
            return resumed
        if waiting["type"] == "selection":
            resolved = dict(state.get("resolved_intents", {}))
            resolved[waiting["task_id"]] = adapter.select(waiting, reply.get("message", ""))
            return {**resumed, "resolved_intents": resolved}
        task = next(t for t in ExecutionPlan.model_validate(state["plan"]).tasks if t.id == waiting["task_id"])
        child = yield method_io(adapter, "resume", waiting["trade"], user_id=state["user_id"], authorization=runtime.context["authorization"],
                               session_id=state["session_id"], request_id=runtime.context["request_id"], reply=reply)
        results = dict(state["results"])
        results[task.id] = adapter.result(task, child).model_dump()
        yield notify(runtime.context, "emit", "trade_state", {"task_id": task.id, "status": child["status"]})
        return {**resumed, "results": results}

    def compose(state):
        return {"output": execution_view(state)}

    def graph_node(flow):
        if asynchronous:
            async def node(state, runtime: Runtime[FoodAgentRuntime]):
                return await run_async_flow(flow(state, runtime))
        else:
            def node(state, runtime: Runtime[FoodAgentRuntime]):
                return run_sync_flow(flow(state, runtime))
        return node

    graph = StateGraph(FoodAgentState, context_schema=FoodAgentRuntime)
    for name, node in [("orchestrator", plan_node), ("memory", memory_node), ("schedule", schedule),
                       ("replan", replan_node), ("wait", wait_node)]:
        graph.add_node(name, graph_node(node))
    graph.add_node("compose_response", compose)
    graph.add_edge(START, "orchestrator")
    graph.add_edge("orchestrator", "memory")
    graph.add_edge("memory", "schedule")
    graph.add_conditional_edges("schedule", lambda s: s["phase"], {
        "more": "schedule", "memory": "memory", "wait": "wait", "replan": "replan", "end": "compose_response",
    })
    graph.add_conditional_edges("replan", lambda s: s["phase"], {"memory": "memory", "end": "compose_response"})
    graph.add_edge("wait", "schedule")
    graph.add_edge("compose_response", END)
    return graph.compile(checkpointer=checkpointer)


def run_food_agent(message: str, authorization: str = "", session_history: list | None = None,
                   session_id: str = "", user_id: str = "", request_id: str | None = None, **kwargs) -> dict:
    from uuid import uuid4

    from app.orchestration.service import get_orchestration_service
    return get_orchestration_service().turn(message=message, authorization=authorization,
             session_history=session_history or [], session_id=session_id or uuid4().hex, user_id=user_id,
             request_id=request_id or uuid4().hex, **kwargs)
