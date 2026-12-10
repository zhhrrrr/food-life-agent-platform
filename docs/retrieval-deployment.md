# 推荐检索部署、迁移与验收

## 上线顺序

1. 先部署 Java Business Service。通过当前 Gateway 验证 `/api/shop/discovery`、`/api/shop/discovery/snapshots` 和已有 `/api/package/trade-snapshots`。在测试数据库分别核对价格、评分、销量、地区过滤、分页、空结果和权限。销量榜和价格榜应在完整有效记录上与直接执行的核对 SQL 一致。
2. 在预发布 Agent 配置 `JAVA_GATEWAY_BASE_URL`、`JAVA_BUSINESS_BASE_URL`、相应的 Gateway 内部凭据以及 `ES_ENABLED`、`MILVUS_ENABLED`。按现用模型设置 `EMBEDDING_PROVIDER`、`EMBEDDING_MODEL`、`EMBEDDING_BASE_URL`、`RAG_EMBEDDING_DIMENSIONS` 及凭据。托管模型在标识不变的情况下升级时，显式修改 `EMBEDDING_REVISION`。需要重排时按环境开启 `RAG_RERANK_ENABLED` 并设置模型及凭据。配置项列表见 [Agent 环境变量样例](../ai/food-agent-api/.env.example)。
3. 当 ES 和 Milvus 仍指向旧版本时，新代码兼容现有 Milvus 集合。旧集合没有独立的 Embedding 指纹，向量复用从新集合启用。维度或模型变更需要重建全量向量，在读侧切换时同步更新查询向量配置。
4. `LEGACY_PROMOTION_INDEXES_ENABLED` 默认关闭。活动、优惠券的在线查询经现有交易 API。先在预发布对优惠券模板、用户券、拼团与秒杀入口验证后再推广。停用期间 RabbitMQ 活动与优惠券索引消息正常确认，已有 ES 索引及 Milvus 集合继续存放供回滚。

## 新建与切换索引

1. 记录 `shops`、`packages`、`reviews`、`rules` 两库当前每个别名的物理目标、文档数、Embedding 模型版本、维度和配置。检查磁盘与配额，将 `ES_REBUILD_KEEP_VERSIONS`、`MILVUS_REBUILD_KEEP_VERSIONS` 设为至少 2。每次切换保存实际上一版本的位置和配置。
2. 先在隔离环境用相同数据验证。正式操作安排维护窗口，暂停索引消费和定时对账，保留消息积压，并暂停影响索引文档的数据变更，或在重建后先补齐这段时间的变化再开放查询。一次按选定 Scope 提交重建。维护接口需要 `X-Agent-Admin-Token` 请求头，值来自 `AGENT_ADMIN_TOKEN`。

   ```http
   POST /api/agent/indexes/rebuild
   Content-Type: application/json

   {"scopes":["shops","packages","reviews","rules"]}
   ```

3. 重建会校验新物理目标的写入结果和文档数，然后按 Scope 切换向量集合与 ES 索引的别名。核对两个别名目标、返回的 `failed`、样本实体 ID、`embedding_hash`、维度以及搜索样本。在修改模型或维度的情况下，入口保持维护状态，直至各 Agent 实例使用同一新配置并通过检索验证。
4. 恢复消费，先运行一次低风险对账，随后检查 RabbitMQ 积压、重试及死信。抽查文本变更、价格变化和下架后，重新启用定时对账及已有的过期文档清理策略。

   ```http
   POST /api/agent/indexes/reconcile
   Content-Type: application/json

   {"scopes":["shops","packages","reviews","rules"],"prune_stale":false}
   ```

## 故障处置与回滚

- 构建阶段校验失败时，当前别名继续服务。从首次切换尝试开始，响应超时或确认失败后保留相关物理资源。看到 `search_rebuild_alias_repair_required` 时，从日志取目标名称，逐个检查两个存储的真实别名状态和文档数。两个存储的别名切换分别执行，失败可能产生混合状态。
- 回滚时先暂停索引更新和查询入口，将受影响 Scope 的 ES 和 Milvus 别名恢复到已记录且验证过的上一版本。同步恢复查询侧的模型、版本、维度和 Agent 版本，再用样本复查搜索和交易预览。之后恢复消费并做对账校验。
- 如果回滚需要旧版推荐重新使用活动、优惠券索引，先设置 `LEGACY_PROMOTION_INDEXES_ENABLED=true`，从 Java 导出重建 `activities` 和 `coupons`，验证停用期间的变更已补齐后再切回旧 Agent。保留旧物理索引和集合至回滚窗口结束。

## 本次验证结果

| 验证 | 实际结果 |
| --- | --- |
| Python `python -m pytest -q -rs` | 689 通过，3 跳过。覆盖三种推荐模式、候选游标超 500、检索分批超 1,000、故障降级、Embedding 复用、索引切换保护，以及现有 Agent、交易和 DAG 回归。跳过 2 项需要独立 PostgreSQL 库的测试和 1 项需要 Milvus Lite 的测试。 |
| Java `mvn -B test`（JDK 17） | 122 通过。新增的 SQL 和接口测试在 H2 的 MySQL 兼容模式及 MockMvc 中验证真实 Mapper、完整范围排序、分页、硬条件、参数拒绝和批量快照。 |
| `verify-company-readiness.ps1` 静态检查 | 架构检查通过。运行时冒烟、Java、Python 和前端阶段在此命令中跳过，Java、Python 已单独全量执行。 |

使用现有 `scripts.evaluate_rag` 评测，同一批 `evals/rag_retrieval_cases.jsonl` 共 62 条，`K=5`。基线为独立导出的 `345aea7`，对照为重构工作区。两次均禁用 ES、Milvus，验证空后端路径。

| 指标 | 基线 | 重构后 |
| --- | ---: | ---: |
| 正向案例命中 | 0 / 54 | 0 / 54 |
| 拒绝案例通过 | 8 / 8 | 8 / 8 |
| Hit rate、Recall、MRR、nDCG @5 | 0 | 0 |
| 空后端路径 p95 | 0.12 ms | 0.11 ms |

另外用相同的一条商家记录、相同的内存 Elasticsearch/Milvus 测试替身运行两个版本的 `SearchIndexer`。初次建档后改变价格 Metadata，每次更新的 Embedding 批次数由 **1 降至 0**。同时改变实际文本时，基线和新版均为 1。两次实验的 ES 均写入新文档，向量记录仍为一条。模型版本或维度变化的测试确认重新向量化。

在线质量、延迟和同步成本需在具备 Java Gateway、测试 MySQL 数据、Elasticsearch、Milvus、RabbitMQ 和模型配置的环境复测。本次未执行这些真实服务的跨进程端到端验证，未切换或清理任何线上索引。上表的空后端数据只能验证无召回行为。

有完整环境时，用同一数据快照、同一模型和相同 Top-K 分别运行基线与新版本。`evaluate_rag` 用于比较纯检索，把结构化和混合模式以及生成的业务事实一并纳入 Answer Evaluation。将 Java 排名顺序与数据库核对，并记录各查询模式的 p95、Embedding 请求/文档数和两库写入操作数。RabbitMQ 需验证消费失败重投、重复消息和对账后结果收敛。

```powershell
cd ai/food-agent-api
python -m scripts.evaluate_rag --cases evals/rag_retrieval_cases.jsonl --top-k 5
python -m scripts.evaluate_agent --kind rag
```
