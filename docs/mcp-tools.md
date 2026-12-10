# Tool 与 MCP 架构

Food Life 的交易工具由 18 项本地查询和 10 项本地写操作组成。MCP 开放其中 15 项查询，3 项工作流查询和 10 项写操作由内部 Agent 使用。RecommendAgent 的 `recommend_discover_business` 和 `recommend_shop_snapshots` 属于独立的推荐检索工具注册表，继续供内部调用。

```mermaid
flowchart LR
    Client[外部 MCP Client] --> Transport[Streamable HTTP 与 MCP Internal Token]
    Transport --> Server[MCP Server 与只读白名单]
    Server --> Adapter[McpTradeAdapter]
    Adapter --> Runtime[ToolRegistry、ToolExecutor 与 ToolBudget]
    App[内部 RecommendAgent 与 TradeAgent] --> Runtime
    Runtime --> Handler[现有 Tool Handler 与 HTTPX]
    Handler --> Gateway[Spring Cloud Gateway 与用户认证]
    Gateway --> Service[Business Service 或 Trade Service]
```

## MCP 查询工具与 Java 接口

所有工具调用都需要 `x-mcp-internal-token`。下表的用户认证列表示是否还需要提供 `Authorization`。收藏、评价、订单及个人优惠券的业务访问权限由 Java 服务执行。

| MCP 工具 | Java `GET` 接口 | 用户认证 |
| --- | --- | --- |
| `trade_get_package_snapshot` | `/api/package/trade-snapshot/{packageId}` | 无需登录 |
| `trade_get_package_snapshots` | `/api/package/trade-snapshots` | 无需登录 |
| `trade_list_coupon_templates` | `/api/trade/coupons/templates` | 需要 |
| `trade_list_my_coupons` | `/api/trade/coupons/mine` | 需要 |
| `trade_list_group_buy_teams` | `/api/trade/group-buy/teams` | 需要 |
| `trade_get_group_buy_team` | `/api/trade/group-buy/teams/{teamId}` | 需要 |
| `trade_list_my_group_buy_orders` | `/api/trade/group-buy/orders` | 需要 |
| `trade_get_order` | `/api/trade/orders/{orderId}` | 需要 |
| `trade_list_my_orders` | `/api/trade/orders` | 需要 |
| `trade_get_shop_homepage` | `/api/shop-homepage/{shopId}` | 需要 |
| `trade_list_favorite_shops` | `/api/favorites/shops` | 需要 |
| `trade_get_my_order_review` | `/api/reviews/my/order/{orderId}` | 需要 |
| `trade_get_group_buy_activity` | `/api/trade/group-buy/activities/package/{packageId}` | 需要 |
| `trade_list_seckill_activities` | `/api/trade/seckill/activities` | 需要 |
| `trade_get_seckill_activity` | `/api/trade/seckill/activities/{activityId}` | 需要 |

批量套餐快照支持 1 至 50 个正整数 ID。带 `limit` 或 `page_size` 的工具使用各自现有的默认值，允许 1 至 50。秒杀活动列表默认最多 20 条，`package_id` 可省略。收藏工具使用现有业务客户端的 `pageSize=20`，MCP 参数为空。请求的业务对象必须通过现有 Pydantic 模型的严格校验。MCP 保留 `readOnlyHint` 和结构化响应。

## 内部交易工作流工具

| 本地专用查询 | 用途 |
| --- | --- |
| `trade_preview_normal_order` | 计算订单预览与应付金额 |
| `trade_get_seckill_request` | 核对异步秒杀请求及异常恢复 |
| `trade_get_payment` | 核对支付状态及交易恢复 |

| 本地写操作 | 本地写操作 |
| --- | --- |
| `trade_create_order` | `trade_create_group_buy` |
| `trade_submit_seckill` | `trade_prepare_alipay` |
| `trade_sync_payment` | `trade_cancel_order` |
| `trade_apply_refund` | `trade_favorite_shop` |
| `trade_review_order` | `trade_redeem_order_local` |

写操作通过原有的交易预览、LangGraph Interrupt、用户确认及实时复核。幂等和恢复流程继续使用已有 `operation_id` 与回执。交易内部调用继续使用本地 ToolExecutor。

## 权限与部署

1. 在 Agent 环境设置 `MCP_ENABLED=true` 和独立的 `MCP_INTERNAL_TOKEN`。默认端点为 `/mcp/`，挂载点由 `MCP_MOUNT_PATH` 配置。根据客户端访问地址配置 `MCP_ALLOWED_HOSTS`，包括实际使用的端口。需要校验浏览器 Origin 时配置 `MCP_ALLOWED_ORIGINS`。环境变量见 [Agent 配置示例](../ai/food-agent-api/.env.example)。
2. 客户端在初始化、发现和调用等 MCP HTTP 请求中发送 `x-mcp-internal-token`。需要访问用户业务数据时同时发送该用户的 `Authorization`。用户令牌转发至 Gateway，MCP Internal Token 只在 MCP 入口和 Adapter 校验。
3. `MCP_EXPOSED_TOOL_NAMES` 同时用于注册、发现和 Adapter 授权。只有已注册且 `risk=read` 的工具才可开放。SDK 接收的原始 JSON 参数按现有模型校验，拒绝额外字段、越界值和不匹配的类型。Context 与认证头由服务端提供。工具注解只描述能力，实际限制由 Adapter 与 ToolExecutor 执行。
4. 本地配置和 Nacos 的 Gateway、Business Service 登录排除列表均显式包含 `/api/package/trade-snapshots`。单个套餐与单个快照采用数字 ID 路径。原有套餐写操作继续经过各自的认证和内部调用保护。

工具执行沿用默认三级线程池。Run Pool 4、Agent Task Pool 3、Tool Handler Pool 8。内部单批最多 8 个工具请求，预算默认为 30 秒、24 次执行尝试，单次超时 10 秒。MCP 每个请求执行一项已注册工具。条件性重试、指数退避和 Deadline 由共享执行器处理，只读调用默认最多尝试 3 次，写操作由内部工作流单次提交。

## 验收

Python 全量测试 735 项通过，3 项跳过。使用实际 MCP SDK 的 ASGI 应用验证发现、调用、认证头、Schema 和响应，并通过 HTTPX 替身检查 6 个新工具的 Java 路径、查询参数及用户令牌。跳过的是两项需要独立 PostgreSQL 的测试及一项需要 Milvus Lite 的测试。

Java 全量测试 134 项通过，其中网关权限测试 15 项。测试运行实际网关认证过滤器，读取仓库的本地和 Nacos 配置，覆盖匿名套餐访问与其他路径的授权。

仓库的微服务边界和架构静态检查通过，套餐路径检查已同步使用精确的公开路径。

```powershell
mvn -B test
cd ai/food-agent-api
.\.venv\Scripts\python.exe -m pytest -q -rs
```

本次验证使用测试环境与业务 HTTP 替身。真实 Gateway、Redis 会话、Nacos 部署和 Java 微服务联调仍需在部署环境执行。
