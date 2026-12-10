# 推荐检索架构

RecommendAgent 使用一次 `RecommendQueryRewrite` 同时理解请求、提取条件并提出查询模式。业务代码根据用户原话、会话和画像的可信来源校验参数，再选择结构化、语义或混合检索。三条路径都通过原有 DAG 和 `TaskArtifact` 向下游交付结果。

## 整体架构

```mermaid
flowchart LR
    User[用户请求] --> Graph[LangGraph 与 DAG Scheduler]
    Memory[会话与用户画像] --> Graph
    Graph --> Recommend[RecommendAgent]
    Graph --> Support[SupportAgent]
    Graph --> Trade[TradeAgent 与 HITL]
    Recommend --> Rewrite[RecommendQueryRewrite 与代码路由]
    Rewrite --> Discovery[ToolRegistry 与 ToolExecutor]
    Rewrite --> Rag[RagRetriever]
    Discovery --> Gateway[Java Gateway 与 BusinessDiscoveryController]
    Trade --> Gateway
    Gateway --> DB[(MySQL)]
    Support --> Rag
    Rag --> ES[(Elasticsearch BM25)]
    Rag --> MV[(Milvus ANN)]
    Rag --> Fusion[RRF 与 Reranker]
    Discovery --> Evidence[业务事实与 References]
    Fusion --> Evidence
    Evidence --> Artifact[TaskResult 与 TaskArtifact]
    Artifact --> Trade
    Artifact --> Support
    DB --> Outbox[Outbox 与 RabbitMQ]
    Outbox --> Indexer[EsSyncConsumer 与 SearchIndexer]
    DB --> Export[Java 文档导出与定时对账]
    Export --> Indexer
    Indexer --> ES
    Indexer --> MV
```

## 执行流程

```mermaid
flowchart TD
    Q[当前请求与会话上下文] --> R[同一次改写提取模式、条件和排序]
    R --> V[代码校验依据与构建查询]
    V --> M{查询模式}
    M -->|structured| SQL[SQL 全量筛选、排序和计数后分页]
    SQL --> A[按 SQL 顺序生成列表或计数]
    M -->|hybrid| IDs[SQL 游标扫描符合硬条件的全部实体 ID]
    IDs --> F[按 ID 分批限定 ES 与 Milvus 召回]
    M -->|semantic| S[按知识范围召回 BM25 与 ANN]
    F --> RR[归并各路排名并执行 RRF 和重排]
    S --> RR
    RR --> W[按模式校验实时事实]
    W --> G[根据证据生成回答]
    A --> Artifact[事实、选项、References 与 TaskArtifact]
    G --> Artifact
    SQL -. 失败 .-> U[返回查询不可用]
    IDs -. 扫描不完整 .-> U
```

| 模式 | 场景 | 结果依据 |
| --- | --- | --- |
| `structured` | 精确价格、地区、评分筛选，销量、评分、价格榜单，总数与分页 | `DiscoveryQuery` 经白名单工具进入 Java，MyBatis 绑定参数。`DiscoveryPage` 的 `total` 和排序来自全部符合条件的有效数据。每页最多 50 条，相同指标值以 ID 打破并列。 |
| `semantic` | 口味、环境、菜品描述、评价、用餐场景 | `RagRetriever` 运行 BM25 和 ANN，经 RRF 和可配置的 Reranker 融合。需要展示实时价格、评分或购买条件时，使用相应业务 API。 |
| `hybrid` | 同时包含硬性业务条件与语义需求 | Java 按 ID 每页最多返回 500 个候选。检索端每批最多 100 个 ID，归并每个召回渠道，再融合和重排。入选实体使用原 SQL 条件复核，然后覆盖实时事实。预算耗尽、SQL 分页前后不完整或复核失败时，返回查询不可用。 |

店铺价格使用人均价，套餐价格使用当前金额，金额以分为单位。销量按对应商家或套餐的业务销量字段排序，评分以店铺评分为准，套餐评分引用其所属店铺。地区使用业务表的 `area` 值。商家须有效，套餐须在售、可购买且所属商家有效。全平台榜单从请求本身提取条件，避免历史预算缩小排名范围。多次 HTTP 游标请求各自读取数据库，最终复核负责剔除已失效或不再满足条件的结果。

ES 批次使用相同检索范围和 `dfs_query_then_fetch` 使同一范围内 BM25 分数可比较。Milvus 按实际距离度量合并批次，ANN 保留近似召回特性。两路任一路不可用时，允许另一条在同一过滤范围内继续提供证据。现有调用预算和软超时下，两路请求继续顺序执行。

## 模块与数据契约

| 模块 | 职责 |
| --- | --- |
| `app/recommend/chain.py`、`app/recommend/discovery.py` | 改写、路由、只读工具、游标完整性校验、SQL 回答和混合实时复核。 |
| `BusinessDiscoveryController`、`BusinessDiscoveryRepository`、`IBusinessDiscoveryMapper.xml` | 通过现有 Gateway 转发 `GET /api/shop/discovery` 和 `GET /api/shop/discovery/snapshots`。接口只公开有效目录数据，限制候选 ID 和分页大小，并通过白名单控制排序。套餐实时快照、活动与优惠券继续通过已有业务及交易 API 读取。 |
| `SearchDocument`、`SearchHit`、`RetrievalResult`、`RagContext` | 保留业务实体文档 ID，复用检索组织和引文格式。SQL 文档保留真实值和顺序，SQL 结构化路径无需构造向量或 BM25 分数。 |
| `RecommendResult`、`AgentChainResult`、`TaskArtifact` | RecommendAgent 交付商家和套餐 ID、业务事实及 References。购买咨询由 TradeAgent 查询实时选项，再通过 `TaskArtifact` 交给后续交易任务。交易任务继续按工具授权、订单预览和确认流程执行。SupportAgent 继续检索平台规则并接收上游产物。 |
| `SearchDocumentRepository`、`SearchIndexer`、`EsSyncConsumer` | Java 生成文档并导出，消费者执行幂等更新，定时对账修复漏写或跨库不一致。商家文档用名称、类别、地区、地址及营业时间。套餐写入介绍和使用说明，评价写入原文以及关联名称。 |

## 存储职责

| 数据 | MySQL / 业务 API | Elasticsearch | Milvus |
| --- | --- | --- | --- |
| 商家描述、特色与环境、套餐描述与组成、评价正文 | 业务原始记录及关联 | BM25 与必要的筛选 Metadata | 文本向量、实体关联 Metadata、`embedding_hash` |
| 地区、价格、评分 | 业务事实源，支持筛选和排名 | 支持兼容与展示的文档 Metadata | 兼容和检索范围所需 Metadata |
| 库存、销量、订单状态 | 实时查询、榜单与交易校验 | 购买条件由业务 API 确认 | 交易变更无需更新向量 |
| 活动、优惠券 | 交易工具读取活动与优惠券接口 | 旧索引保留为回滚资源，默认停止维护 | 旧集合保留为回滚资源，默认停止维护 |
| 平台规则 | 由仓库规则文档构建 | BM25 | ANN |

完整文档 Hash 用于对账。新 Milvus 集合另存 `embedding_hash`，指纹覆盖实际输入文本、模型与服务配置、模型修订号和向量维度。Metadata 变化时复用同指纹的有效向量。向量不存在、指纹变化或维度不符时重新生成。库存、销量、订单状态事件不进入无关索引更新。ES 写入失败时，重试可复用已落库的向量。评价统计回写同事务发布商家索引事件，定时对账也会对比 Java 文档中关联字段的变化。

当前商家表没有独立的特色、环境或介绍字段，相关证据来自已有评价及其他实际文本。套餐人数和过敏原也没有完整结构化字段，回答使用文本证据和明确的核实提示。线上切换和验证方式见 [检索部署与索引迁移](retrieval-deployment.md)。
