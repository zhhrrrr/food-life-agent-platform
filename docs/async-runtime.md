# Python Agent 异步并发架构

## 架构对比

| 层 | 重构前 `d52b8b3` | 当前实现 |
| --- | --- | --- |
| HTTP 与运行管理 | 同步入口把运行提交到 4 线程池，Future 注册表负责进程内并发 | FastAPI 异步入口校验并持久化请求，经 `asyncio.Lock` 管理的任务注册表最多保留 4 个运行。Lease 确认后返回 HTTP 202。 |
| FoodGraph、TradeGraph | 同步图调用及同步保存器 | `ainvoke` 启动或恢复，使用 `aget_state`、`aupdate_state` 与 `durability="sync"`。两个图继续独立管理状态和 `thread_id`。 |
| DAG | 读任务由 3 个线程调度 | 只读协程并发，通过每进程的 Semaphore 限制为 3，单任务失败保留独立结果。任务轮次继续遵守 DAG 依赖、Retry、Replan 和 `TaskArtifact`。 |
| 工具与模型 | 同步工具处理、同步 HTTP 与模型调用 | 异步 ToolExecutor 和 MCP 入口，共用权限、参数、预算与容量规则。Java Gateway、模型、Embedding、Reranker 使用异步 HTTP 池。 |
| 持久化与 SSE | 同步 SQLite/PostgreSQL，SSE 在事件循环中读取同步数据库 | `aiosqlite` 或 psycopg 异步连接池，配套异步 Checkpoint 保存器。SSE 异步读取数据库，并用进程内通知加速即时事件。 |

```mermaid
flowchart TD
    Client[FastAPI 请求] --> Submit[202 请求受理与数据库 Lease]
    Submit --> Registry[RunTasks 强引用与限流]
    Registry --> Run[Agent Run asyncio.Task]
    Run --> Food[FoodGraph.ainvoke]
    Food --> Plan[Planner、Memory 与 DAG]
    Plan --> Read[依赖满足的只读 DAG Tasks]
    Plan --> Adapter[受控 TradeWorkflowAdapter]
    Adapter --> Trade[TradeGraph.ainvoke]
    Trade --> Interrupt[持久化确认、参数补全或外部结果等待]
    Read --> Tool[异步 ToolExecutor 与模型客户端]
    Trade --> Tool
    Tool --> IO[共享 AsyncClient、Redis 和 Java Gateway]
    Tool --> Pool[有界同步 I/O 线程池]
    Food --> DB[(Checkpoint、Lease、回执与事件)]
    Trade --> DB
    Client --> SSE[独立 SSE 推送协程]
    SSE --> DB
    DB --> Notify[提交后的进程内事件通知]
    Notify --> SSE
```

## Task 生命周期与恢复

- ASGI Lifespan 建立 Gateway HTTP、模型和 Redis 客户端，以及两个图的数据库资源。关闭时停止接收新 Run，给运行中的任务留出收尾时间，随后取消剩余任务、停止异步记忆投递并释放连接。同步兼容入口仍供已有调用方和测试使用。普通 `/api/agent/chat` 与独立交易接口由请求协程等待结果，客户端依然接收原有响应格式。
- `RunTasks` 通过 `asyncio.create_task` 提交运行并持有强引用。提交时比较进程内请求指纹，运行退出时清理注册表。数据库在同一事务拿到 Lease、保留 `request_id` 与参数指纹。其他进程可查看该请求的持久化记录。短暂的 Lease 交接在 HTTP 受理前重试，持续冲突返回 409。
- DAG 为可执行的只读任务创建协程，隔离失败并约束截止时间。任务协程按指数退避异步等待重试。阻塞处理器超时后占用对应线程的容量，直至底层实际退出。交易任务仍由 Adapter 按依赖顺序执行。
- 双图等待用户输入时保存 Interrupt 并结束当次调用。回复创建新的一轮 Run，在原 `thread_id` 上用 `Command(resume=...)` 恢复。确认仍绑定原 `confirmation_id` 与参数。客户端断开之后已受理的 Run 可以继续运行。
- 写操作提交前保存原 `operation_id`，并透传幂等键。超时或取消可能发生在 Java 完成交易之后，调用方继续通过原交易工作流恢复及核对。自动重试仅适用于可重试的只读调用。
- SSE 以数据库里的事件 ID 重放，支持 `Last-Event-ID`、分页补读、请求筛选和心跳。回执、记忆投递任务与对应的 `snapshot`、`turn_finished` 在同一事务落库。同进程用 Condition 唤醒连接，多进程每 200 毫秒从数据库补读。PostgreSQL 对同一 Run 的事件写入按行锁次序提交，避免游标越过尚未提交的低序号事件。

## 模块与 I/O 边界

| 源码 | 职责 |
| --- | --- |
| `app/core/async_runtime.py`、`app/main.py`、`app/api/{runs,chat,trade}.py` | Task 受理、超时与关闭，FastAPI 生命周期、HTTP 入口和 SSE。 |
| `app/core/persistence.py`、`app/trade/storage.py`、`app/memory/delivery.py` | SQLite/PostgreSQL、Checkpoint、跨进程 Lease、请求与交易回执、异步记忆投递。沿用现有表结构。 |
| `app/orchestration/{service,executor,planner,registry,trade_adapter}.py`、`app/graph/{food_graph,semantic_router}.py`、`app/trade/{service,workflow}.py` | 双图编排与恢复、异步 DAG、语义路由、任务产物与交易适配。 |
| `app/tools/`、`app/mcp/server.py`、`app/trade/{gateway_client,actions,purchase,chain,tool_selector,intent}.py` | 共享工具机制、异步 MCP 分发、Java HTTP 请求与并发查询互相独立的购买事实。 |
| `app/llm/`、`app/rag/`、`app/recommend/`、`app/support/`、`app/agents/`、`app/memory/{session_memory,long_term_memory,preferences}.py` | 模型结构化输出、原生异步 Embedding/重排、异步推荐与客服、Redis 和 Java 记忆。 |
| `tests/test_async_*.py`、`tests/test_persistent_orchestration.py`、`tests/test_trade_workflow.py`、`scripts/benchmark_agent_concurrency.py` | 协程、持久化、双图与取消恢复回归，以及与原实现的可复现基准。 |

ES 与 Milvus 检索沿用同步 SDK，通过独立有界线程池执行。各渠道在使用同一候选范围的前提下可以重叠执行。Pika 管理的 RabbitMQ 消费、搜索就绪探针、索引维护及定时对账继续使用原同步后台实现，保留其 ACK、重投和 Alias 语义。`aiosqlite` 自身通过后台线程访问 SQLite，连接数量设有上限。

## 部署与验证

安装更新后的 `requirements.txt`。现有 SQLite 路径或 `RUNTIME_DATABASE_URL` 可继续使用，启动时加载原 Checkpoint 与回执。Windows 使用 README 中的 `--loop asyncio:SelectorEventLoop`，满足 psycopg 异步连接要求。Java 服务和 REST 接口沿用当前版本。

测试覆盖真实 ASGI Lifespan、HTTP 202、DAG 并发和异常隔离、SSE 暂停与重放、同步 Checkpoint 转异步恢复、双图确认、交易执行后取消、回执与终态原子落库，以及不同进程对同一持久化 Lease 的争用。

Python 全量测试 769 项通过，4 项跳过。三项需要独立 PostgreSQL，一项需要 Milvus Lite。Java 全量测试 134 项通过，仓库架构静态检查通过。

```powershell
cd ai/food-agent-api
.\.venv\Scripts\python.exe -m pytest -q -rs
```

有独立测试 PostgreSQL 时设置 `TEST_POSTGRES_URL` 执行该组测试。正式 Java、模型、ES、Milvus 和 RabbitMQ 的端到端延迟仍需在部署环境测试。

## 同环境并发基准

Windows、Python 3.12，本地 SQLite，每场景 40 请求和 8 个模拟用户。每轮包含一次模拟规划和两个独立模拟读任务，每次 I/O 延时均为 40 ms。基线使用从 `d52b8b3` 单独导出的代码。两个版本使用同一套脚本和虚拟环境，按场景依次执行。任务完成率要求两个读任务均成功。延迟覆盖提交到读取持久化运行状态，内存为 `tracemalloc` 捕获的 Python 分配峰值。

| 版本 | 并发 | 完整成功 | 部分失败 | 总吞吐 / 完整成功每秒 | P50 / P95 / P99 ms | 事件循环延迟 P95 ms | 峰值线程 | 峰值 Python KiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 同步基线 | 1 | 40 / 40 | 0 | 4.56 / 4.56 | 206.91 / 383.61 / 405.26 | 11.0 | 10 | 459 |
| 异步 | 1 | 40 / 40 | 0 | 4.60 / 4.60 | 206.29 / 374.98 / 396.66 | 10.0 | 6 | 538 |
| 同步基线 | 4 | 30 / 40 | 10 | 8.44 / 6.33 | 401.22 / 942.36 / 1049.17 | 11.0 | 28 | 734 |
| 异步 | 4 | 40 / 40 | 0 | 7.57 / 7.57 | 491.02 / 810.12 / 829.62 | 0.0 | 15 | 2,130 |

4 路并发下，旧执行器的读槽满时部分任务直接失败。新版在截止时间内等待读槽，完成率为 100%，P50 和 Python 分配峰值上升。总吞吐包含部分失败，用完整成功吞吐衡量有效处理率。表中事件循环延迟 0.0 ms 是本次 Windows 时钟和采样分辨率下的结果。实验使用模拟 I/O，不外推至生产网络、数据库或模型负载。

```powershell
# 在基线代码中使用同一脚本，将 --mode 改为 sync。
.\.venv\Scripts\python.exe -m scripts.benchmark_agent_concurrency --mode async --requests 40 --concurrency 4 --io-ms 40
```
