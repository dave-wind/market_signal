# 工具与API参考

日常使用先看根目录的 [README](../README.md)。本页是详细参考；以下命令均在项目根目录执行。

# 美股量化研究接口：Python + FastAPI + Codex + 长桥 MCP

当前工作方向：优先用Codex + 长桥skills/MCP动态研究并解释市场，再把稳定重复的步骤逐步脚本化。见[RESEARCH_PLAYBOOK.md](RESEARCH_PLAYBOOK.md)。以下API与规则引擎作为可调用计算工具，普通研究对话不要求先跑完整验收流程。

支持三种入口：判断市场、动态筛选公司、手动输入代码分析。**策略评分不是上涨概率，当前版本是待验证的研究原型。** 不包含下单、账户操作或自动交易。

## 快速启动

需要 Python 3.12+。在项目根目录执行：

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m market_signal serve --port 8765
```

打开 <http://127.0.0.1:8765/docs>。完整已测试依赖版本在 requirements-lock.txt。

本次工作环境的隔离解释器在 work/market-signal-venv/Scripts/python.exe；复制到其他电脑时请按上面新建环境。

## 三个主要能力

| 需求 | 接口 | CLI |
|---|---|---|
| 判断当前市场 | GET /v1/market | python -m market_signal market |
| 动态候选股评分与筛选 | POST /v1/screen | python -m market_signal screen |
| 输入代码分析 | POST /v1/analyze 或 GET /v1/analyze/NVDA | python -m market_signal analyze NVDA |
| 历史验证 | POST /v1/backtest | python -m market_signal backtest NVDA |
| 生成 Codex 的 MCP 采集计划 | GET /v1/mcp-plan | python -m market_signal plan |

### 手动查询

```powershell
Invoke-RestMethod http://127.0.0.1:8765/v1/analyze/NVDA

$body = '{"symbol":"NVDA","strategy":"rebound","profile":"technical","account_usd":10000,"available_cash_usd":10000,"risk_per_trade_usd":100,"total_loss_budget_usd":1500}'
Invoke-RestMethod http://127.0.0.1:8765/v1/analyze -Method Post -ContentType application/json -Body $body
```

profile=technical 判断价格、成交量与市场时机；profile=quality 另外要求最近一季与TTM自由现金流为正、营收TTM增速至少5%、净利率至少10%，财报不过期。银行、保险不能套用这套企业FCF标准。报告只有发布日期而无发布时间时，保守地到下一天才允许使用，避免盘中重放引用当天收盘后披露的数字。

strategy=trend 为趋势修复交易；strategy=rebound 为急跌后的反弹交易。日线策略不会宣称已经识别5分钟级别的反转。

## Codex 如何调用长桥 MCP

**Python 服务不能直接使用本次聊天里的 MCP 授权。** 默认架构是：

```text
用户：扫描美股 / 看市场 / 分析 AAPL
                ↓
Codex 读取 AGENTS.md 和 docs/AGENT_WORKFLOW.md
                ↓
运行 plan → 用已连接的长桥 MCP 动态发现候选股、取行情与财报
                ↓
导出 MCP JSON → import-mcp 标准化 → 本地 Python 引擎 / FastAPI
                ↓
Codex 解读结构化结果、列明不满足条件与缺失数据
```

候选股来自 screener_search，不是 NVDA、AMD 等固定名单。市场ETF和杠杆ETF的映射属于指标/产品配置，不是股票池。

复制这个指令给位于本项目中的 Codex：

> 按 docs/AGENT_WORKFLOW.md，通过长桥 MCP 动态扫描美股。先判断市场，再做质量+趋势筛选。本轮最多补齐40个候选股的数据，报告覆盖范围；没有满足条件的股票就返回空名单。不要使用旧快照冒充当前行情。

单股指令：

> 按 docs/AGENT_WORKFLOW.md，用长桥 MCP 更新 AAPL 和所需基准数据，运行单股分析。分别给我质量条件和短线时机的判断，不把评分解释为胜率。

### 更新 MCP 快照

当前数据格式见 data/runs/2026-11-07/mcp_export.json及[采集协议](AGENT_WORKFLOW.md)：需明确adjustment/session，财务认证还需口径和时点信息。data/snapshots/下的旧导出仅保留历史原文，不应补写未经验证的元数据。支持工具原始JSON或MCP content包装。candles支持普通OHLCV行或压缩数组 [日期,开,高,低,收,量]。

```powershell
python -m market_signal import-mcp data/runs/2026-11-07/mcp_export.json
python -m market_signal screen --profile quality
python -m market_signal analyze CAT --profile quality
```

API也支持 POST /v1/normalize-mcp、/v1/screen-payload、/v1/analyze-payload，可直接接收 agent 每轮提供的数据，不必写入共享文件。

上述导入会写入data/current_snapshot.json，不修改冻结快照；本轮导出只有CAT、BE和三个市场基准的日线，其余粗筛标的不具备完整深度数据。可通过MARKET_SIGNAL_DATA_PATH显式指定数据文件；没有当前文件时回退冻结演示快照。**这些数据均有真实历史日期；报价过期会阻止入场。** as_of只用于历史重放，输出mode=replay、actionable_now=false。

## 市场指标

已接通并实测：标普/纳指指数、VIX、长桥市场温度，以及 SPY、QQQ、RSP、SOXX、IWM、HYG、LQD、IEF、TLT、UUP 的行情。

- VIX：标普期权隐含波动率；不等于 CNN 恐惧与贪婪综合指数。
- RSP/SPY、IWM：市场广度和大小盘参与度的代理。
- HYG/LQD：信用风险的ETF代理，受久期、利率影响；不冒充信用利差。
- IEF/TLT：国债价格/久期风险代理；不冒充10年国债收益率。
- UUP：美元期货ETF代理；不冒充DXY本体。
- VIX3M、VXN、MOVE、HY OAS、10年国债收益率、期权认沽认购比、CNN贪恐值：接口支持有来源/时间戳的输入；本次没有取到的字段显示 missing，不填0。

市场候选样本中站上200日线的比例也会计算，并明确标为“样本广度”，不冒充全市场广度。

目前市场评分由日线价格与广度代理构成；宏观项单独展示，fresh VIX>=30 或 VIX缺失时阻止新增杠杆信号。这个宏观叠加层尚未做历史验证，日线回测不包含它。

## 实时 SDK：可选

如果未来希望脱离 Codex 直接拉行情，可安装官方 longbridge 包，并在本机设置 LONGBRIDGE_APP_KEY、LONGBRIDGE_APP_SECRET、LONGBRIDGE_ACCESS_TOKEN。不要把密钥发到聊天或写入源码。

```powershell
python -m pip install longbridge
python -m market_signal refresh-sdk SPY QQQ RSP SOXX NVDA
```

或者设置 MARKET_SIGNAL_PROVIDER=longbridge，让单股接口实时查询。**SDK适配器只负责行情，不负责动态发现股票、财报、事件和产品分类；动态筛选仍由 Codex + MCP 完成。** 本次未设置独立SDK凭据，因此没有声称验证了SDK认证和实时权限。

## 历史验证与限制

```powershell
$env:MARKET_SIGNAL_DATA_PATH = "data/snapshots/2026-11-06/longbridge_snapshot.json"
python -m market_signal backtest NVDA --strategy trend --output work/nvda_backtest.json
python -m market_signal backtest QLD --strategy rebound
Remove-Item Env:\MARKET_SIGNAL_DATA_PATH
python -m unittest discover -s tests -v
```

回测示例显式选用冻结历史；新结果写work，不覆盖原报告。此处临时环境变量使用后清除。

信号只用已收盘日线，下一交易日才允许触发买入；计入双边成本、跳空和保守的止盈止损顺序。历史按时间60/40分为开发段与留出段，不随机打乱。单标的内不重叠持仓，逐日盯市计算回撤。

**实测发现：NVDA趋势规则在留出段19笔交易中，盈利频率约31.6%，净亏损约405美元。** 这套简单规则尚未证明稳定优势，不能包装成“高胜率模型”。详见 data/backtests/2026-11-06/validation_summary.json。历史频率也不是下一次交易的上涨概率；probability_up 保持 null。

其他限制：采用前复权日线；历史股票池/退市股未还原，存在选股偏差；事件日历不完整；流动性、滑点和报价权限会影响实盘结果；单标的回测没有模拟组合相关性；质量筛选及宏观叠加层不包含在技术回测中。

data/snapshots/2026-11-06/quarantined_rows.json 记录SOXL的一根异常历史日线。没有编造修正价格：SOXL只使用该异常日期之后的历史数据。

## 手动关注标的 BE

已通过同一MCP数据流程加入Bloom Energy（BE），未为它修改策略权重或买入规则。manual_symbols与动态发现的universe分开记录。

```powershell
python -m market_signal analyze BE --profile quality
python -m market_signal analyze BE --strategy rebound --profile technical
```

HTTP入口为 /v1/analyze/BE。报告见 BE_RESEARCH.md，结构化结果见 data/examples/2026-11-06/be_quality_example.json 和 data/examples/2026-11-06/be_technical_example.json。旧版示例曾返回wait；当前查询因报价过期返回blocked_data，质量分析还需验证现金流口径及TTM观测时间。这不等于公司没有长期价值。


2026-11-07 接手验证及 rules-0.2.0 数据契约变更见 [VALIDATION_REPORT.md](VALIDATION_REPORT.md)。真实采集与验证结果位于 data/runs/2026-11-07/；原冻结快照保留。
