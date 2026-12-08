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
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8500
```

在另一个终端从仓库根目录启动网页端，随后打开 `http://localhost:5173`。

```powershell
cd food-life-agent-web
npm ci
npm run dev
```

## 验证

安装网页端和 Agent 依赖后，在仓库根目录运行架构检查、Java 测试、前端构建与测试、Python 测试。

```powershell
.\scripts\verify-company-readiness.ps1 -SkipRuntimeSmoke
```

## 第三方代码

`food-domain-patterns` 内的 xfg-wrench 模板保留原作者署名，并按 Apache 2.0 许可分发。参见 [第三方声明](THIRD-PARTY-NOTICES) 和 [Apache 2.0 许可文本](food-domain-patterns/LICENSE-APACHE)。
