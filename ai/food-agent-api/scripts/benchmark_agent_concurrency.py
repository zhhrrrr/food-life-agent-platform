"""Compare bounded Run and DAG scheduling with the same simulated I/O and SQLite workload."""

import argparse
import asyncio
import json
import threading
import time
import tracemalloc
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.config import Settings
from app.orchestration.models import AgentTask, ExecutionPlan
from app.orchestration.registry import CapabilitySpec
from app.orchestration.service import OrchestrationService
from app.tools.runtime import close_tool_pools


def percentile(values, fraction):
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * fraction))], 2) if ordered else None


async def benchmark(*, mode, requests, concurrency, io_seconds):
    native = mode == "async"
    capabilities = {"recommend.run": "recommend", "support.run": "support"}
    tasks = [AgentTask(id=f"read_{agent}", agent=agent, capability=capability, objective="read")
             for capability, agent in capabilities.items()]

    class Planner:
        def draft(self, message):
            return ExecutionPlan(run_id="bench-run", goal=message, tasks=tasks, confidence=1.0, reason="bench", source="rules")

        def plan(self, message, **kwargs):
            time.sleep(io_seconds)
            return self.draft(message)

        async def aplan(self, message, **kwargs):
            await asyncio.sleep(io_seconds)
            return self.draft(message)

        def replan(self, _plan, _results):
            return None

    def read(_):
        time.sleep(io_seconds)
        return {"response": "ready", "rag_mode": "benchmark"}

    async def aread(_):
        await asyncio.sleep(io_seconds)
        return {"response": "ready", "rag_mode": "benchmark"}

    async def monitor(stop, lag, counts):
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            due = loop.time() + 0.005
            await asyncio.sleep(0.005)
            lag.append(max(0, loop.time() - due) * 1000)
            counts.append(threading.active_count())

    with TemporaryDirectory(prefix="food-agent-bench-") as directory:
        settings = Settings(
            orchestration_checkpoint_path=str(Path(directory) / "runs.sqlite"), runtime_database_url="",
            llm_router_enabled=False, long_term_memory_enabled=False, session_memory_enabled=False,
            orchestration_max_replans=0, orchestration_max_parallel_tasks=3,
        )
        options = {"initialize": False} if native else {}
        registry = {capability: CapabilitySpec(agent, read, **({"ahandler": aread} if native else {}))
                    for capability, agent in capabilities.items()}
        service = OrchestrationService(settings, planner=Planner(), registry=registry, **options)
        if native:
            await service.astart()

        capacity = asyncio.Semaphore(concurrency)
        latencies, successes, errors = [], [], []

        async def send(index):
            args = {"user_id": str(index % 8 + 1), "authorization": "", "session_id": "bench",
                    "request_id": f"request-{index}", "message": "benchmark"}
            async with capacity:
                started = time.perf_counter()
                ok = False
                try:
                    accepted = await service.asubmit(**args) if native else await asyncio.to_thread(service.submit, **args)
                    run_id = accepted["run_id"]
                    key = service.config(args["user_id"], run_id)["configurable"]["thread_id"]
                    if native:
                        entry = service.run_tasks.tasks.get(key)
                        if entry:
                            await entry[1]
                        result = await service.aview(args["user_id"], run_id)
                    else:
                        with service.future_lock:
                            future = service.futures.get(key)
                        if future:
                            await asyncio.wrap_future(future)
                        result = await asyncio.to_thread(service.view, args["user_id"], run_id)
                    status = result["execution_status"]
                    ok = status == "completed" and len(result["task_statuses"]) == 2 and all(
                        item["status"] == "succeeded" for item in result["task_statuses"]
                    )
                    if not ok:
                        errors.append(status)
                except Exception as exc:
                    errors.append(type(exc).__name__)
                finally:
                    elapsed = (time.perf_counter() - started) * 1000
                    latencies.append(elapsed)
                    if ok:
                        successes.append(elapsed)

        stop = asyncio.Event()
        lag, threads = [], []
        ticker = asyncio.create_task(monitor(stop, lag, threads))
        tracemalloc.start()
        started = time.perf_counter()
        try:
            await asyncio.gather(*(send(index) for index in range(requests)))
            seconds = time.perf_counter() - started
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
            stop.set()
            await ticker
            if native:
                await service.aclose()
            else:
                await asyncio.to_thread(service.close)
            close_tool_pools()

    return {
        "mode": mode, "requests": requests, "concurrency": concurrency, "io_ms": io_seconds * 1000,
        "completed_two_tasks": len(successes), "errors": {status: errors.count(status) for status in sorted(set(errors))},
        "elapsed_s": round(seconds, 3), "requests_s": round(requests / seconds, 2),
        "success_s": round(len(successes) / seconds, 2),
        "latency_ms": {f"p{int(p * 100)}": percentile(latencies, p) for p in (.5, .95, .99)},
        "loop_lag_p95_ms": percentile(lag, .95), "peak_threads": max(threads, default=0),
        "peak_python_kib": round(peak / 1024),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("sync", "async"), required=True)
    parser.add_argument("--requests", type=int, default=40)
    parser.add_argument("--concurrency", type=int, choices=(1, 2, 3, 4), default=4)
    parser.add_argument("--io-ms", type=int, default=40)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(benchmark(mode=args.mode, requests=args.requests,
                                            concurrency=args.concurrency, io_seconds=args.io_ms / 1000))))


if __name__ == "__main__":
    main()
