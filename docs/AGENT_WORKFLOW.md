# Codex + Longbridge MCP 调用协议

默认入口改为docs/RESEARCH_PLAYBOOK.md的轻量研究流程。下面的完整采集协议用于明确请求的扫描、规则分析或回测；普通解释、主题探索和研究追问不需要先跑完整plan。长桥skills提供研究步骤，现有Python提供可复核计算。

2026-11-07 / rules-0.2.0 采集契约：

- 有日线的导出必须明确提供 adjustment=forward、session=regular，不能由标准化器猜测复权口径。
- 必须检查文本截断提示以及 JSON 内的 `_truncated` 标记；有任一标记都要重取。
- static_info 的上市交易所和粗筛成员资格不能证明产品类型；为每个新代码提供有依据的 instrument_profiles。未知类型阻断。
- cash_flows 要求 qf、币种、四个连续独立季度、负号资本支出及有效披露日期。额外提供 cashflow_metadata[代码]={basis: discrete_quarter, unit: currency_units, source: 核验依据}；未能对照发行人核实独立季度与单位时不填写认证字段，系统省略财务认证并明确返回数据不足。
- 当前 screener 的TTM指标没有历史版本；导出 metrics_as_of 记录真实观测时间。不得用今天的净利率/增长率认证过去的质量信号。旧快照缺这些证据时会被质量门槛阻断。
- 财报发布日期冲突必须保留供应商原文并标记待核对。只有日期、没有时间时继续按下一日可用处理。
- 例子之外的真实代码 CAT 已于本轮通过 analyze-payload 验证。默认旧快照未包含新代码时，GET 返回422是数据缺失；先执行MCP补齐，不能假定Python会自动继承MCP授权。
- 目前只对银行、保险等金融业显式返回 unsupported_financial_sector；没有实现银行资本充足率/保险偿付能力模型。
- 一轮采集记录粗筛页数、去重代码数、深度预算及未覆盖数量。发行人跨股票类别去重尚无通用ID支持；不得把唯一代码数量说成唯一公司数量。

本次实测与剩余限制见 VALIDATION_REPORT.md。data/runs/2026-11-07 保存新数据；原 data 快照不覆盖。

## 1. 识别用户入口

- 看市场：python -m market_signal plan --mode market
- 自动筛选：python -m market_signal plan --mode screen --max-candidates 40 --profile quality
- 单股问诊：python -m market_signal plan --mode analyze --symbol AAPL

plan 输出的是工具调用清单；REPLACE_WITH_RESOLVED_SYMBOL(S)是待编排占位符，不能原样传给MCP。

## 2. 动态发现股票

执行plan中的screener_search。默认粗筛：美国上市、市值>=100亿美元、净利率>=10%、营收TTM增速>=5%、股价>=5美元。指标单位以screener_indicators为准：筛选参数的marketcap单位为“亿”，返回值需核实；本次返回marketcap为原始美元数值。

按size/page分页读取，直到实际返回覆盖total，或达到用户指定预算。记录总候选数、实际粗筛读取数和深度评估数。市值排序只是预算有限时的采集顺序，不是最终推荐排序。需要找中小盘时调整粗筛和排序，而非沿用大市值优先。

对候选调用static_info，核对交易所、名称和产品类型，排除OTC和不适用的产品。按发行人去重多类股票。不要因名称含“3X”就把产品当成普通股票。QLD/SOXL的映射已内置；其他ETF通过instrument_profiles提供kind、leverage、benchmark、source。未知产品不会自动按1倍处理。

## 3. 读取行情、现金流和市场背景

需要SPY、QQQ、RSP历史日线作为市场主干，SOXX作为半导体/杠杆产品基准。可补充IWM、HYG、LQD、IEF、TLT、UUP。指数已实测的代码为.VIX.US、.SPX.US、.IXIC.US。

所有日线统一前复权、常规交易时段，至少205根已完成日线，建议请求300根；回测另取更长历史。使用plan提供的压缩_jq避免工具输出截断。看到TRUNCATED必须重取，不能把残缺结果当完整历史。

质量筛选额外调用financial_statement(kind=CF,report=qf)，保留最新4季report_txt、fp_end、rpt_date以及cash_oper/capex字段。脚本会计算TTM和最近季度FCF。未报告满4季或缺失capex时，标记pending，不编造。不要把CF行的yoy字段当作已验证同比；本次观察到部分字段更接近环比，应从对应期间原始数额计算。

财报只能使用as_of当时已披露的数据。若需看毛利、盈利修正、估值或重大事件，由Codex继续读取对应财报、filings、news等，再标注补充分析；这些尚未纳入技术回测。

如果用户单独输入代码，仍应读取上述市场数据与该标的日线、static_info。单股质量分析可执行一次只返回该公司的粗筛/指标查询，或提供标准化fundamentals。对不满足粗筛的股票仍可做技术分析，不能因没进候选池就假称不存在。

宏观观测写入macro，格式为：

```json
{"vix":{"value":25.1,"timestamp":"2026-11-06T10:42:01-05:00","source":"Longbridge .VIX.US","unit":"index_points","max_age_seconds":180}}
```

支持键：vix、vix3m、vxn、move、hy_oas_bps、us10y_pct、dxy、equity_put_call_ratio、breadth_200dma_pct、cnn_fear_greed、longbridge_temperature。缺失就保留missing。长桥market_temperature可作为longbridge_temperature，不能称为CNN贪恐指数。VIX期货ETF价格不能填入vix。

数据读取按每批1-2个调用运行；遇到限流按返回提示退避重试。历史和财报可以缓存，**最后再刷新所有目标、基准和市场代理的报价**，避免采集过程中报价已经超时。

## 4. 导出并运行

导出JSON形状：

```json
{
  "fetched_at":"2026-11-06T10:50:00-05:00",
  "adjustment":"forward",
  "session":"regular",
  "quotes":[],
  "candles":{"AAPL.US":[]},
  "screener":{"total":522,"items":[]},
  "static_info":[],
  "cash_flows":{"AAPL.US":{}},
  "event_calendar":{},
  "macro":{},
  "instrument_profiles":{},
  "notes":[]
}
```

字段内容来自实际MCP响应；不要把此空壳当作行情。quotes为quote返回数组，cash_flows为statement原始返回对象，candles为原始OHLCV或压缩数组。

运行import-mcp，然后market / screen / analyze。或调用normalize-mcp之后使用screen-payload / analyze-payload，以避免多个agent同时覆盖文件。

## 5. 用户可读输出

给出：

1. 数据截至何时；日线最后已完成哪一天；盘中行情是否只是未确认反弹。
2. 市场阶段、VIX和广度/信用/利率代理；哪些原始指数缺失。
3. 实际股票池覆盖范围；候选与通过买入条件的股票分开列。
4. 对每只标的：质量条件、技术条件、未满足项、入场触发/失效点、按风险预算计算的股数。
5. 如策略尚未验证出优势，明确说出；不输出臆造的胜率。

当返回blocked_data时先更新数据；不能降低有效期或把历史as_of冒充当前结果。当返回wait时说明等待什么条件，不必强行选出买入对象。
