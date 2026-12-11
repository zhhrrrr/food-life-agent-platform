import asyncio
import multiprocessing
import json

import httpx
import pytest
from fastapi import HTTPException
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from typing_extensions import TypedDict

from app.core.config import Settings
from app.core.persistence import RuntimeDatabase
from app.memory.delivery import MemoryDelivery
from app.memory.long_term_memory import LongTermMemoryService
from app.memory.session_memory import AgentMemoryClient, SessionMemoryService
from app.trade.actions import ActionResult
from app.trade.storage import TradeStorage


def test_async_transactions_rollback_and_share_sqlite_file(tmp_path):
    database = RuntimeDatabase(str(tmp_path / "runtime.sqlite"))
    with database.connect() as db:
        db.execute("CREATE TABLE record (value TEXT)")
        db.execute("INSERT INTO record VALUES (?)", ("existing",))

    async def write():
        async with database.aconnect() as db:
            await db.execute("INSERT INTO record VALUES (?)", ("committed",))
        with pytest.raises(RuntimeError, match="interrupted transaction"):
            async with database.aconnect() as db:
                await db.execute("INSERT INTO record VALUES (?)", ("rolled back",))
                raise RuntimeError("interrupted transaction")

    asyncio.run(write())
    with database.connect() as db:
        assert db.execute("SELECT value FROM record ORDER BY rowid").fetchall() == [
            ("existing",), ("committed",),
        ]


def test_async_sqlite_saver_resumes_sync_checkpoint(tmp_path):
    class State(TypedDict):
        answer: str

    def ask(state):
        return {"answer": interrupt("Confirm selection")}

    workflow = StateGraph(State)
    workflow.add_node("ask", ask)
    workflow.add_edge(START, "ask")
    workflow.add_edge("ask", END)
    config = {"configurable": {"thread_id": "same-checkpoint"}}
    database = RuntimeDatabase(str(tmp_path / "workflow.sqlite"))
    try:
        original = workflow.compile(checkpointer=database.checkpointer())
        original.invoke({"answer": ""}, config, durability="sync")
    finally:
        database.close()

    async def resume():
        try:
            graph = workflow.compile(checkpointer=await database.acheckpointer())
            pending = await graph.aget_state(config)
            assert pending.tasks[0].interrupts[0].value == "Confirm selection"
            result = await graph.ainvoke(Command(resume="approved"), config, durability="sync")
            assert result == {"answer": "approved"}
        finally:
            await database.aclose()

    asyncio.run(resume())
    try:
        assert workflow.compile(checkpointer=database.checkpointer()).get_state(config).values == {"answer": "approved"}
    finally:
        database.close()


def test_async_leases_and_receipts_interoperate_with_other_storage_instances(tmp_path):
    path = str(tmp_path / "leases.sqlite")
    original = TradeStorage(path)
    original.reserve("run", "first", {"message": "hello"})
    original.remember("run", "first", {"message": "hello"}, {"message": "world"})
    first = TradeStorage(path, initialize=False)
    second = TradeStorage(path, initialize=False)

    async def compete():
        await first.asetup()
        await second.asetup()
        try:
            async with first.alease("run") as check:
                await check()
                with pytest.raises(HTTPException) as conflict:
                    async with second.alease("run"):
                        pytest.fail("two workers acquired the same lease")
                assert conflict.value.status_code == 409
                assert await first.areplay("run", "first", {"message": "hello"}) == {"message": "world"}
                await first.areserve("run", "second", {"message": "hi"})
                await first.aremember("run", "second", {"message": "hi"}, {"message": "there"})
            async with second.alease("run") as check:
                await check()
        finally:
            await first.database.aclose()
            await second.database.aclose()

    asyncio.run(compete())
    assert original.replay("run", "second", {"message": "hi"}) == {"message": "there"}


def test_cancelled_operation_requires_explicit_reconciliation(tmp_path):
    path = str(tmp_path / "operations.sqlite")
    storage = TradeStorage(path, initialize=False)
    calls = []

    async def run():
        await storage.asetup()
        sent = asyncio.Event()
        gateway_wait = asyncio.Event()

        async def send():
            calls.append("send")
            sent.set()
            await gateway_wait.wait()

        async def reconcile():
            calls.append("reconcile")
            return ActionResult(status="success", message="Payment verified")

        try:
            task = asyncio.create_task(storage.aexecute("payment", {"order": 7}, send))
            await asyncio.wait_for(sent.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            duplicate = await storage.aexecute("payment", {"order": 7}, send)
            assert duplicate.status == "uncertain"
            result = await storage.aexecute("payment", {"order": 7}, reconcile, recover=True)
            assert result.status == "success"
            assert await storage.aexecute("payment", {"order": 7}, send) == result
        finally:
            await storage.database.aclose()

    asyncio.run(run())
    assert calls == ["send", "reconcile"]


def test_async_session_memory_load_and_append_use_authenticated_java_api():
    async def handler(request):
        assert request.headers["authorization"] == "Bearer user-token"
        if request.method == "GET":
            assert request.url.path == "/api/user/agent-memory/sessions/dinner"
            return httpx.Response(200, json={"code": "0000", "data": {"sessionId": "dinner", "version": 2}})
        assert request.url.path == "/api/user/agent-memory/sessions/dinner/turns"
        payload = json.loads(request.content)
        assert payload["user"] == "Find a restaurant"
        assert payload["runId"] == "agent-run"
        return httpx.Response(200, json={"code": "0000", "data": {"sessionId": "dinner", "version": 3}})

    async def chat():
        settings = Settings(session_memory_enabled=False)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            memory = SessionMemoryService(settings, java_client=AgentMemoryClient(settings, async_client=http))
            context, source = await memory.aload("dinner", user_id="7", authorization="Bearer user-token")
            assert source == "mysql"
            assert context.version == 2
            assert await memory.aappend(
                "dinner", user_id="7", authorization="Bearer user-token", user="Find a restaurant",
                assistant="Let's look", intent="recommend", run_id="agent-run",
            ) == "durable"

    asyncio.run(chat())


def test_async_memory_delivery_shares_transaction_and_survives_restart(tmp_path):
    posts = []

    async def handler(request):
        assert request.headers["x-internal-call"] == "food-life-agent"
        assert "authorization" not in request.headers
        assert request.url.path.startswith("/api/internal/agent-memory/7/sessions/dinner")
        if request.method == "POST":
            posts.append(json.loads(request.content)["assistant"])
        return httpx.Response(200, json={"code": "0000", "data": {"sessionId": "dinner", "version": 1}})

    class Cache:
        async def eval(self, *_args):
            return 1

    async def enqueue_and_drain():
        settings = Settings(
            session_memory_enabled=True, session_summary_enabled=False, long_term_memory_enabled=False,
            gateway_trusted_secret="test-secret", orchestration_checkpoint_path=str(tmp_path / "memory.sqlite"),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            first = MemoryDelivery(settings, initialize=False, http_client=http, async_redis_client=Cache())
            try:
                await first.asetup()
                with pytest.raises(RuntimeError, match="abort receipt"):
                    async with first.database.aconnect() as db:
                        await first.aenqueue_result(
                            "7", "dinner", "rolled-back", "Hello", {"response": "discard", "intent": "general", "run_id": "r"}, db=db,
                        )
                        raise RuntimeError("abort receipt")
                async with first.database.aconnect() as db:
                    await first.aenqueue_result(
                        "7", "dinner", "receipt", "Hello", {"response": "keep", "intent": "general", "run_id": "r"}, db=db,
                    )
            finally:
                await first.aclose()
            second = MemoryDelivery(settings, initialize=False, http_client=http, async_redis_client=Cache())
            try:
                await second.asetup()
                await second.adrain()
                await second.adrain()
                async with second.database.aconnect() as db:
                    cursor = await db.execute("SELECT status,payload FROM memory_jobs")
                    assert await cursor.fetchall() == [("DONE", "{}")]
            finally:
                await second.aclose()

    asyncio.run(enqueue_and_drain())
    assert posts == ["keep"]


def test_async_long_term_memory_profile_and_recall_apply_existing_trade_policy():
    history_calls = []

    async def handler(request):
        assert request.headers["authorization"] == "Bearer token"
        if request.url.path.endswith("/profile"):
            data = [{"memoryKey": "favorite", "valueJson": '{"values":["hot pot"]}'}]
        elif request.url.path.endswith("/profile/food_preference/favorite"):
            assert json.loads(request.content)["sourceTurnId"] == "turn-1"
            data = {}
        else:
            assert request.url.path.endswith("/events/search")
            history_calls.append(json.loads(request.content))
            data = [{"eventId": "history-1", "eventType": "trade_completed", "content": "Previously ordered soup"}]
        return httpx.Response(200, json={"code": "0000", "data": data})

    class NoVectorModel:
        async def aembed_query(self, text):
            raise RuntimeError("Vector lookup unavailable")

    async def remember_and_recall():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            settings = Settings(long_term_memory_enabled=True, rag_rerank_enabled=False)
            service = LongTermMemoryService(
                settings, java_client=AgentMemoryClient(settings, async_client=http), embeddings=NoVectorModel(),
            )
            await service.aremember_explicit("我喜欢火锅", "7", "Bearer token", "turn-1")
            profile = await service.aload_profile("7", "Bearer token")
            assert profile == {"favorite": ["hot pot"]}
            assert await service.acontext_for_task("trade", "buy lunch", "7", "Bearer token", profile=profile) == {}
            result = await service.acontext_for_task("recommend", "lunch", "7", "Bearer token", profile=profile)
            assert result["events"][0]["event_id"] == "history-1"
            assert result["events"][0]["historical"] is True

    asyncio.run(remember_and_recall())
    assert len(history_calls) == 1
    assert history_calls[0]["query"] == "lunch"


def test_async_preference_extraction_discards_unsubstantiated_llm_values(monkeypatch):
    from app.memory.preferences import PreferenceExtraction, PreferenceUpdate, apreference_updates

    async def extract(**_kwargs):
        return PreferenceExtraction(updates=[
            PreferenceUpdate(key="favorite", values=["火锅"], evidence="记住火锅很合我口味"),
            PreferenceUpdate(key="avoid", values=["海鲜"], evidence="记住火锅很合我口味"),
        ])

    monkeypatch.setattr("app.llm.structured_output.ainvoke_structured_output", extract)
    result = asyncio.run(apreference_updates("记住火锅很合我口味", settings=Settings(llm_router_enabled=True)))
    assert [(update.key, update.values) for update in result] == [("favorite", ["火锅"])]
def _hold_lease_in_process(path, ready, release):
    async def run():
        database = RuntimeDatabase(path)
        storage = TradeStorage(path, database=database, initialize=False)
        try:
            await storage.asetup()
            async with storage.alease("shared", request_id="first", payload={"message": "hello"}):
                ready.set()
                if not await asyncio.to_thread(release.wait, 10):
                    raise TimeoutError("test worker was not released")
        finally:
            await database.aclose()

    asyncio.run(run())


def test_async_sqlite_lease_and_request_reservation_are_visible_across_processes(tmp_path):
    context = multiprocessing.get_context("spawn")
    ready, release = context.Event(), context.Event()
    path = str(tmp_path / "multiprocess.sqlite")
    process = context.Process(target=_hold_lease_in_process, args=(path, ready, release))

    async def verify():
        database = RuntimeDatabase(path)
        storage = TradeStorage(path, database=database, initialize=False)
        try:
            assert await storage.amatching_request("shared", "first", {"message": "hello"})
            with pytest.raises(HTTPException, match="正在执行"):
                async with storage.alease("shared"):
                    pytest.fail("two processes acquired the same lease")
        finally:
            await database.aclose()

    process.start()
    try:
        assert ready.wait(10)
        asyncio.run(verify())
    finally:
        release.set()
        process.join(12)
        if process.is_alive():
            process.terminate()
            process.join(5)
    assert process.exitcode == 0
