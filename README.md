# Food Life Agent Platform

美食生活平台，包含店铺与套餐发现、优惠券、普通购买、拼团、秒杀、支付与退款。用户可以通过网页浏览，也可以通过对话获取推荐和订单预览，再确认下单。

## 项目结构

| 目录 | 职责 |
| --- | --- |
| `food-life-agent-web` | Vue 3 和 TypeScript 网页端 |
| `ai/food-agent-api` | FastAPI Agent 服务、推荐、工具编排和交易确认 |
| `food-gateway-service` | 统一路由、鉴权与流量治理 |
| `food-user-service` | 账号、个人资料与会话记忆 |
| `food-business-service` | 店铺、套餐、库存、评价与收藏 |
| `food-trade-service` | 下单、优惠券、拼团、秒杀、支付与退款 |
| `deploy`、`scripts` | 本地基础设施、配置和验证脚本 |

## 本地运行

以下命令在 Windows PowerShell 中运行。准备 JDK 17、Maven、Node.js 22、Python 3.12，以及运行中的 MySQL 和 Redis。按本地环境配置 `deploy/nacos/configs` 中的数据库和服务连接。

在仓库根目录启动基础设施、Java 服务和网关。

```powershell
.\scripts\start-infra-all.ps1
.\scripts\start-local-services.ps1 -IncludeGateway -Restart
```

在另一个终端启动 Agent。按需在 `.env` 中填写模型配置，将 `GATEWAY_TRUSTED_SECRET` 设置为网关使用的内部调用密钥。

```powershell
cd ai/food-agent-api
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8500 --loop asyncio:SelectorEventLoop
```

在另一个终端从仓库根目录启动网页端，随后打开 `http://localhost:5173`。

```powershell
cd food-life-agent-web
npm ci
npm run dev
```

## 搜索索引维护

推荐 Agent 根据请求选择 SQL、语义检索或两者结合。全平台价格、评分和销量由 MySQL 排名后分页。店铺、套餐和评价索引用于语义推荐。优惠券、拼团和秒杀的交易查询从 Java 服务读取实时数据。详见 [推荐检索架构及流程图](docs/retrieval-architecture.md) 和 [检索部署、迁移与验收](docs/retrieval-deployment.md)。

`LEGACY_PROMOTION_INDEXES_ENABLED` 默认为 `false`。此时，索引重建和对账默认处理 `shops`、`packages`、`reviews` 和 `rules`。管理接口收到包含 `activities` 或 `coupons` 的显式请求时返回 `INDEX_SCOPE_INVALID`。启用搜索同步消费者时，历史活动和优惠券消息会正常确认，现有 Elasticsearch 索引、Milvus 集合及别名会保留。

恢复旧索引维护时，将此变量设为 `true` 并重启 Agent。可通过 `POST /api/agent/indexes/rebuild` 从 Java 导出重建 `activities` 和 `coupons`，补齐停用期间的变更。此开关仅控制索引维护。若需恢复旧版推荐对这些索引的查询，需要同时回退 Agent 版本。

## MCP 工具

通过 `MCP_ENABLED=true` 启用 Streamable HTTP MCP 接口。15 个目录和交易查询工具对通过身份验证的 MCP 客户端开放。交易预览、支付和秒杀恢复查询，以及所有交易写操作，由内部工作流执行。部署参数、工具清单及 Java 接口映射见 [Tool 与 MCP 架构](docs/mcp-tools.md)。

## Agent 并发运行

FastAPI 生命周期管理异步客户端、运行任务和两张 LangGraph。`/api/agent/runs` 以 HTTP 202 受理，通过 SSE 查看进度。SQLite 或 PostgreSQL 持久化运行、事件、Lease 和交易回执。异步数据库使用现有文件和表，Windows 启动命令指定 psycopg 所需的 Selector 事件循环。详见 [异步架构、恢复语义与并发实测](docs/async-runtime.md)。

## 验证

安装网页端和 Agent 依赖后，在仓库根目录运行架构检查、Java 测试、前端构建与测试、Python 测试。

```powershell
.\scripts\verify-company-readiness.ps1 -SkipRuntimeSmoke
```

## 第三方代码

`food-domain-patterns` 内的 xfg-wrench 模板保留原作者署名，并按 Apache 2.0 许可分发。参见 [第三方声明](THIRD-PARTY-NOTICES) 和 [Apache 2.0 许可文本](food-domain-patterns/LICENSE-APACHE)。
