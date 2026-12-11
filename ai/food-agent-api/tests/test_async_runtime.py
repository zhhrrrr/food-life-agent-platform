import asyncio

import pytest
from fastapi import HTTPException

from app.core.async_runtime import RunTasks
from app.orchestration.executor import ReadTaskExecutor
from app.orchestration.models import AgentTask
from app.orchestration.registry import CapabilitySpec


def test_run_tasks_reuses_same_request_and_isolates_multi_user_jobs():
    async def scenario():
        registry = RunTasks(capacity=2)
        finished = asyncio.Event()
        running = asyncio.Queue()

        async def work(owner):
            await running.put(owner)
            await finished.wait()

        first = await registry.submit("user-a:run", "same", lambda: work("user-a"))
        duplicate = await registry.submit("user-a:run", "same", lambda: pytest.fail("duplicate started"))
        await registry.submit("user-b:run", "same", lambda: work("user-b"))
        assert duplicate is first
        assert {await running.get(), await running.get()} == {"user-a", "user-b"}
        for key, fingerprint, status in [("user-a:run", "changed", 409), ("user-c:run", "same", 503)]:
            with pytest.raises(HTTPException) as error:
                await registry.submit(key, fingerprint, lambda: pytest.fail("blocked operation started"))
            assert error.value.status_code == status
        finished.set()
        await registry.aclose()
        assert not registry.tasks

    asyncio.run(scenario())


def test_run_tasks_cancels_waiters_and_awaits_their_cleanup_on_shutdown():
    async def scenario():
        registry = RunTasks(capacity=1)
        entered = asyncio.Event()
        disposed = asyncio.Event()

        async def work():
            try:
                entered.set()
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                disposed.set()

        entry = await registry.submit("owned", "request", work)
        await entered.wait()
        await registry.aclose(grace_seconds=0)
        assert entry.task.cancelled()
        assert disposed.is_set()
        assert not registry.tasks
        with pytest.raises(HTTPException, match="停止"):
            await registry.submit("next", "request", work)

    asyncio.run(scenario())


def test_async_dag_reads_run_together_and_isolate_nonretryable_failure():
    async def scenario():
        ready = asyncio.Event()
        started = []

        async def worker(state):
            started.append(state["message"])
            if len(started) == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), 0.3)
            if state["message"] == "failure":
                raise ValueError("isolated")
            return {"response": "settled", "references": [{"id": "package-1"}]}

        def sync_worker(_):
            pytest.fail("the async DAG called the synchronous worker")

        executor = ReadTaskExecutor(registry={"recommend.run": CapabilitySpec("recommend", sync_worker, ahandler=worker)})
        tasks = [AgentTask(id=name, agent="recommend", capability="recommend.run", objective=name)
                 for name in ("failure", "success")]
        results = await executor.aexecute_wave(tasks, {}, authorization="", session_history=[], memory_context_by_task={})
        assert results["failure"].status == "failed"
        assert results["failure"].attempts == 1
        assert results["success"].status == "succeeded"
        assert results["success"].artifact.package_ids == [1]

    asyncio.run(scenario())
