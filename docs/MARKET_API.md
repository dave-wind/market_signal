# 行情服务、外部资料导入与模拟账户边界

[项目入口](../README.md) · [行情通道状态](http://127.0.0.1:8767/v1/market-data/status) · [联合研判](http://127.0.0.1:8767/history?mode=research) · [接口契约](http://127.0.0.1:8767/docs)

## 统一研判入口

网页和脚本共用 `POST /v1/research/analyze`。以下三种输入只能选一种，省略 action 时默认 preview。网页没有凭据录入弹窗，调用方也不能把密钥、任意代码、提示词、模型地址或账户身份放进研判请求。

| 输入 | 作用 |
|---|---|
| `{"market":{"symbol":"NVDA.US"}}` | 请求系统采集行情、冻结证据，返回 packet 和模型类型 |
| `{"question":{"operation":"market_evidence","data_revision":17046}}` | 复用明确的数据版本。其他研究问题也可按功能目录填入 question |
| `{"external":{…}}` | external 的结构与市场数据导入相同，接收来自 Codex 或外部程序的公开观测 |

预览成功后，取返回的 packet.question 和 packet.request_id 作为下一次请求的 question 与 expected_id，另传 `"action":"run"`。服务在入队前重建和核对资料，内容已变则返回 409，不能跨版本签发。也可以用 run 直接请求新快照。返回 202 表示已登记任务。通过 `GET /v1/analysis-jobs/{job.id}/result` 取得完成后的原件。重复使用同一证据、版本和引擎会复用任务。没有模型回答时不把计算结果写成研判。Codex 本地自行领取可加 `"dispatch":false`，后续领取和提交接口见[模型接管](RESEARCH_V4.md)。

命令提示符下可以先看状态再用样例复核，两条命令均不会发起新的模型推断。

```bat
research.cmd research runtime
research.cmd research analyze --input data\runs\2026-12-12\backend-api\preview.json
```

配置由进程启动环境和服务端配置文件管理，`GET /v1/research/runtime` 只返回模式、配置是否存在及只读边界，不返回任何凭据。它不保证供应商此刻在线。现有本机继续使用 Codex。独立部署时，设置 `MARKET_SIGNAL_ANALYSIS_MODE=deepseek`、`DEEPSEEK_API_KEY`，必要时设置 `MARKET_SIGNAL_DEEPSEEK_MODEL`，默认模型为 deepseek-flash。也可沿用服务端 agent.json。长桥凭据见下文。富途读取同组 `FUTU_API_KEY`、`FUTU_SECRET` 环境变量，或现有本地配置。不要把密钥放入前端、脚本参数、聊天或仓库。更改模式后重启 API 和执行器。

## 两种工作方式

**独立 Web。** 网页和外部程序调用本机 FastAPI。服务端采集公开市场数据，生成版本号，程序计算指标，任务执行器把冻结事实交给配置好的模型。可设置 `MARKET_SIGNAL_ANALYSIS_MODE=deepseek` 并重启，独立执行研判。这个模式仍需配置模型授权和 MySQL。API 继续只监听 127.0.0.1。正式发布到外网之前还需要身份认证和传输保护。

**本地与 Codex 协作。** Codex 可使用已有版本，也可汇入带来源和时间的外部观测。导入只追加研究记录，不替换自动行情、正式评级、触发器、历史回测或模拟组合。相同资料重复导入会复用原版本。提交到不同模型时，比较证据摘要和各自的结构化回答。模型不能选择任意交易端点、外部 URL 或提交执行代码。

## 如何选择长桥连接

| 通道 | 服务器要求 | 已核验范围 |
|---|---|---|
| terminal_api | 长桥本机终端可用，已有独立授权 | 通过长桥原生 JSON-RPC 访问行情和指定的行情 REST 接口。它独立于 Codex 和 MCP |
| sdk_hmac | 官方 Python SDK 5.7.0 和服务端三项凭据 | 新市场数据接口、报价、证券静态信息、交易日、温度及日线和分钟线等已接入。SDK HMAC 签名已在本机模拟接收端验证。本轮未取得真实三项凭据，不能声称完成了生产密钥直连 |
| 外部汇入 | 调用 import 接口 | 不需要券商登录。仅接受结构化研究输入，不接受账号、密钥或预先计算的结论 |

行情和研判模型分别选择。默认 `MARKET_SIGNAL_QUOTE_TRANSPORT=auto`。三项齐全时使用官方 SDK，没有配置时使用本机终端的行情 API。可显式指定 `sdk` 或 `terminal_api`。独立服务器建议明确设为 `sdk`，缺配置时直接报错。只提供部分凭据或配置不可读时不会自动切到另一身份。历史资料转换仍保留旧版兼容入口，不依赖聊天授权。

SDK 模式为新闻搜索、个股新闻与详情、公告目录、公司简介、披露股东、行业名称、季度报表、盈利预期、估值、宏观历史、经济日历和分红拆股使用固定的公开信息接口。无有效响应时报告缺口，不再启动终端。公告正文优先读取已核对的原始披露链接，SDK 模式下没有终端的备用正文副本。财报回执未返回标的时保留空值并标记 request_only，冲突时拒绝。[本轮数据结构核验](../data/runs/2026-12-12/backend-api/public-coverage.json)使用已有终端授权读取公开响应，不能替代真实 HMAC 联调。[独立模式实测](../data/runs/2026-12-12/backend-api/independent-deepseek.json)采用公开资料导入，在隔离库内禁用终端读取和 Codex 派发，验证请求去重、DeepSeek 推断和结果回读。

### 认证与授权

Windows 可在项目根目录的普通命令提示符运行 `research.cmd longbridge-setup`。本机遮罩输入仅用于行情，先验证 SPY 报价再以当前 Windows 用户的 DPAPI 加密保存。更换机器或系统用户时需重新配置。环境变量优先，独立服务器请在服务端注入，禁止在前端、URL 或聊天内填写。

| 环境变量 | 作用 |
|---|---|
| `LONGBRIDGE_APP_KEY` | 应用标识，对应 X-Api-Key |
| `LONGBRIDGE_APP_SECRET` | 由 SDK 在服务端生成 HMAC-SHA256 签名，不能明文发给网页 |
| `LONGBRIDGE_ACCESS_TOKEN` | 授权身份和权限，对应 Authorization 并参与签名 |

三项共同完成 API Key 认证。OAuth 是另一种方式。行情权限和账户交易授权分开，不能根据能取行情推断可模拟交易。[长桥授权与地区说明](https://open.longbridge.com/zh-CN/docs/qa/general)明确模拟与实盘可以共用 App Key 和 Secret，具体账户取决于实际授权。开发者中心的 App Key 与 CLI 的 OAuth client_id 不通用。仅香港和新加坡账户提供长桥模拟环境。美国 LBUS 账户无模拟环境。不能单靠 `enable_papertrading` 或自报标志证明身份，尤其是 OAuth 和 LBUS。

## 数据流与接口

| 入口 | 用法 |
|---|---|
| GET `/v1/market-data/status` | 查看通道、凭据配置状态、模拟身份及只读开关，不返回密钥 |
| GET `/v1/market-data/quotes?symbols=NVDA.US&symbols=700.HK` | 最多 20 个唯一市场代码，返回常规报价和缺失名单。港股示例使用 700.HK。旧 /v1/research/quotes 仍按最新成交时段取美股报价 |
| POST `/v1/market-data/snapshots` | 示例 `{"symbol":"NVDA.US","derivatives":true,"expiry":"2026-12-18"}`。默认不核对单合约。到期日可省略。新快照短期复用，读取实际时间和版本号 |
| POST `/v1/market-data/import` | 接收 codex、external_api、offline_file 来源。详见[公开行情样例](../data/runs/2026-12-12/market-api/codex-import.json) |
| GET `/v1/market-data/snapshots/{revision}` | 回读固定版本。age_seconds 和 stale 按读取时重算，内部事实仍是原样 |
| POST `/v1/research/prepare` | 示例 `{"operation":"market_evidence","data_revision":17046}`。先检查计算和缺口 |
| POST `/v1/research/runs?expected_id=请求摘要` | 使用相同请求体，复用[统一任务契约](RESEARCH_V4.md)，由 Codex 或 DeepSeek 研判。选择 Codex 时可传 dispatch=false 自行接管 |

```bat
research.cmd research data-status
research.cmd research data-quotes --symbol SPY.US --symbol NVDA.US --symbol 700.HK
research.cmd research data-collect --symbol NVDA.US --derivatives
research.cmd research data-read --revision 17022
research.cmd research data-import --input data\runs\2026-12-12\market-api\codex-import.json
research.cmd research prepare --input data\runs\2026-12-12\market-api\question.json
```

### 为什么优先接这些数据

- **价格与交易时钟。** 常规收盘、盘后成交、日线复权和分钟线各有自身时间。周末返回上次收盘时标记过期。盘口无有效买卖价时不算价差。最近 20 笔成交只看其中最新时段的量加权均价，不当作全天成交。
- **资金分布。** [按交易规模分类的市场成交](https://open.longbridge.com/zh-CN/docs/api/ws-capital-dist)按大、中、小档计算流入减流出，再除以已分类流入与流出合计。方向与价格背离时需要额外证据。不能据此判断某机构的持仓变化或 ETF 份额申赎。
- **期权日统计。** [成交量及未平仓量](https://open.longbridge.com/zh-CN/docs/quote/pull/option-volume-daily)按最后已完成的交易日统计，分别计算认沽除以认购和总规模。各项与此前最多 20 个有效样本的自身中位数比较，至少 10 个有效样本。认购为零时比值缺失。日度成交统计、期权链与单合约实时报价分别验证。客户端权限与 OpenAPI 权限要分开看，见[官方行情说明](https://open.longbridge.com/zh-CN/docs/qa/broker)和[期权报价权限](https://open.longbridge.com/zh-CN/docs/cli/derivatives/option)。
- **估值与活跃度。** PE、PB、换手率和量比均来自采集时点。没有历史版本时不推断历史分位。新增 SPY 成交分布和期权日统计可进入后续综合简报，只有行情日一致才引用。旧卡片保持原来的证据和日期。

## 外部模拟记录

长桥文档提供[买入卖出委托](https://open.longbridge.com/zh-CN/docs/api/submit_order)、[成交](https://open.longbridge.com/zh-CN/docs/api/history_executions)和[股票持仓](https://open.longbridge.com/zh-CN/docs/api/stock_positions)。这些是券商能力。本项目只实现了模拟导出对账，没有开放对券商账户的查询和买卖。当前身份没有独立的模拟授权核验，不把本机登录态传给交易 API。

1. 只允许模拟账户导出的美元、常规时段记录，不包含真实账号、凭据和真实账户资料。POST `/v1/research/paper-reconciliation` 使用固定 `source=longbridge_paper`、currency、day、as_of、day_revision、source_revision、fills、fees_by_order_usd、positions、cash_usd。字段见本机 OpenAPI 的 Export 类型。来源为调用方声明，broker_identity_verified 保持 false。
2. 对账按本地原始模拟账页和正式评级固定。每条成交保留 trade_id、order_id、symbol、side、quantity、price、filled_at。按代码和方向合并分笔，计算成交均价、相对参考收盘的不利价差、数量不足或超额。费用按订单编号只计一次。缺费用时总费用留空。
3. 持仓用原始收盘价估算市值、权重和未实现盈亏。数据不足时不能将未知估值记零。录入现金已是模拟账户日终现金，不重复扣费。暂不处理期权持仓、融资、空头和多币种。GET `/v1/research/paper-reconciliation/{revision}` 读取对照结果，不改变原账本。

## 验证范围

2026-12-12，纽约市场已休市。7 个报价请求有 6 个匹配，D05.SG 未返回。NVDA.US 常规收盘、盘前盘后、前复权与原价、分钟线、成交分布和期权统计均有数据。单张期权报价被拒，休市期间盘口为空。该结果不能验证盘中实时延迟。

[本机签名验证脚本](../scripts/verify_longbridge_api.py)只用虚拟凭据和回环 HTTP 服务。执行 `python -m scripts.verify_longbridge_api` 会独立核对官方 SDK 的请求签名。使用 `python -m scripts.verify_independent_web data/runs/2026-12-12/market-api/codex-import.json` 在隔离数据库下检查无终端、无 Codex 派发的导入和研判。默认使用测试回答，只有加 `--live-deepseek` 才会调用真实模型并计费。本次[独立后端实测](../data/runs/2026-12-12/market-api/standalone-verified.json)与[本地 Codex 研判](../data/runs/2026-12-12/market-api/verified-codex.json)的市场计算摘要相同。早期模型测试曾混淆两类期权比值，最终结果以 option-comparisons/1.2 为准。
