# 联合研判 4.0

研究台现已增加[4.1 独立复核](RESEARCH_41.md)。行业实验保留原登记及评分，补充逐日记录、区间有效性和缺口检查。

[返回项目入口](../README.md) · [本机联合研判](http://127.0.0.1:8767/history?mode=research) · [本机接口说明](http://127.0.0.1:8767/docs)

## 日常用法

需要定时接收大盘与行业综合判断时，使用[板块情报与飞书推送](SECTOR_BRIEFINGS.md)。它有独立的资讯时钟和模型调用设置。联合研判增加了 `news_impact`，用简报版本号 `brief_revision` 读取同一批冻结数据进行独立复核。

先选择研究问题，程序用已提交的市场数据生成证据包。确认标的、日期、口径和缺口后，点击“提交模型研判”。模型解释传导路径、冲突和反证，服务校验返回并归档。任务抽屉和页面底部可以回看。正式评级继续运行原模型。研究任务只写独立研究档案，不能改写正式评级、决定仓位或发出交易。

网页、CLI 和当前 Codex 会话都可以使用这些能力。需要新能力时，先把反复出现的问题写成输入输出契约，再增加 Python 函数、模型模板、API 与测试。不能把临时分析代码、任意提示、SQL、阈值或模型返回的命令当作运行参数。

| 输入示例 | 证据和目标 |
|---|---|
| `{"operation":"strength","symbol":"KO.US","horizon":20}` | 本股、同行和 SPY 同一段收益，单独显示相对两种参照的差值 |
| `{"operation":"transmission","symbol":"KO.US","source_revision":15631}` | 以指定原评级的资料截止时间为界，查看预期差、同财期同币种盈利修订、最多六条当时可见的结构事件与相对强弱。选取依据时不输入原评级结论 |
| `{"operation":"price_check","symbol":"SOXX.US","through":"2026-12-11","horizon":63}` | 对照原价和前复权两种收益与公司行动。可用 1、5、20、63 日。没有独立后复权源，不将简单换基称作第三方核验 |
| `{"operation":"change_review","symbol":"XLE.US","before":13801,"after":14493}` | 只比同模型、标的、入场和到期的两版。未到期不计赢输，中性与缺失单列。可用 validation_revision 固定验证别名版本 |
| `{"operation":"market_risk","through":"2026-12-11"}` | 5／20／63 日实现波动率、20 日回撤、同日 SPX 和 VIX、状态强对照、20 日波动率研究模型 |
| `{"operation":"portfolio_review","session":"2026-12-10"}` | 用该日模拟回执的目标权重和原评级行情计算 63 日样本贝塔、波动和分组方差贡献 |
| `{"operation":"sector_selection","source_revision":15631}` | 用正式收盘版冻结的价格方向与宏观事实比较 11 个行业。模型保留六个方向，其他五项中性。登记前版本仅作研究 |

价格窗口默认使用最近一个已结束交易日，传入 price_revision 时必须同时传 through。只读取现有核验版，缺失不插值。股票与同行的白名单在 [research_v4.json](../config/research_v4.json)。股票身份和同行口径变更需要人工核实并升级相关版本。行业范围来自 [rating_sectors.json](../config/rating_sectors.json)，不含加密信托。上述具体日期和编号是本机已有历史样例。

## 程序调用

通过 `GET /v1/research/capabilities` 取得允许的操作、必引字段和 JSON Schema。先向 `POST /v1/research/prepare` 发送表中的 JSON。状态 blocked_data 时先处理缺口。状态 awaiting_model 表示可以提交，不表示已有模型观点。将同一输入发给 `POST /v1/research/runs?expected_id=<request_id>`，请求摘要若变化会拒绝，先重新核对。返回 202 后按 job_id 跟踪。耗时工作由已有 worker 执行。并发提交相同版本、资料和引擎只会复用一项任务。

| 操作 | HTTP 接口 | research.cmd research 子命令 |
|---|---|---|
| 查看可调用功能 | GET /v1/research/capabilities | capabilities |
| 计算事实并检查缺口 | POST /v1/research/prepare | prepare --input 文件 |
| 交给当前配置的模型 | POST /v1/research/runs | run --input 文件 --expected-id 摘要 |
| 最近研究 | GET /v1/research/runs | history |
| 进度、结果 | GET /v1/analysis-jobs/{job_id} 及其 /result | job 或 result --job-id 编号 |
| Codex 领取和提交 | POST /v1/research/manual-analysis/{job_id}/claim 及其父路径 | claim 或 submit --job-id 编号 |
| 失败后重试 | POST /v1/analysis-jobs/{job_id}/retry | 可从网页任务抽屉重试 |
| 版本归因与实验 | GET /v1/research/validation/cohorts | cohorts |
| 长窗口复核 | GET /v1/research/price-rechecks | price-rechecks |
| 模拟方式对比 | GET /v1/research/paper-comparison | paper-comparison |

例如在项目根目录的命令提示符运行以下指令。先确保研究台及后台已在线。

```bat
research.cmd research capabilities
research.cmd research prepare --input data\runs\2026-12-12\model-audit\examples\strength.json
research.cmd research cohorts
research.cmd research paper-comparison
```

使用当前会话直接接管时，在 run 后加 `--claim-here`，或给 runs 接口加 `dispatch=false`。它只取消这次发往绑定会话的通知，随后仍须按实际 job_id 领取。读取 claim 返回的 requests，遵照各批次的 prompt 和 packet.evidence，按 `{"responses":[{"request_id":"原始请求摘要","result":{...}}]}` 提交。CLI 的 submit 还需 `--input 返回文件`。请勿使用旧版样例答复冒充新任务。领取截止、版本、请求内容或引用不符时不会接受答复。输入冻结后 15 分钟内完成接管。已完成任务可幂等回读，禁止覆盖原答案。

联合研判与正式评级沿用 [analysis.json](../config/analysis.json) 与原任务执行器。默认 Codex 模式的评级任务不调用 DeepSeek。切换为 DeepSeek 模式并重启后，评级任务才改由官方接口调用。独立的板块简报按 [sector_briefings.json](../config/sector_briefings.json) 执行，已启用 DeepSeek。各流程不会在失败时静默切换。程序核验结构和证据范围，语言模型仍可能误解事实，必须复核其解释。

## 自动任务与验证边界

- **价格版本。** 原核验窗口保留 64 个交易日及锚点。独立采集器在常规收盘至少 15 分钟后单独核对富途同日标普现金指数和 VIX，失败后再取。只在实际收齐之后用于新版，不把迟到数据写回旧预测。债券、油价等其他跨市场数据仍按原结算口径，日期不同只作背景。当同日风险确认缺失时，模型不能把上日的确认项冒充今日。
- **长窗口。** 每月首个星期一所在周分批核验 757 个收盘，其他周核验 253 个。范围是行业、登记关注股和固定跨资产参照。每日收盘高峰优先，每轮最多一个代码，间隔约 15 分钟。复核结果有单独的版本、缺失日、争议段和变化日。原始价格、公司行动、当前调仓和历史成绩不被覆盖。服务停机期间不补造观测。
- **价格状态与波动。** 用可核验近窗修正早期 SPY 快照的尾部并保留价格来源，历史截面采用 2023 年起取得的前复权版本。状态对照保留未来第五日回看 20 日时已知的 15 日，只用此前已完成的 5 日变化生成剩余部分。波动率模型用年初前已到期的样本固定拟合岭回归，目标为信号下一收盘起其后 20 个日收益的年化波动率。它与真实上涨概率无关。
- **同覆盖实验。** 独立登记后，从下一个未结束的常规收盘起计 120 个交易日。仅对按时交付的原收盘版生成一次候选任务。六项保留名单与绝对相对动量最强的六项比较。每项均使用冻结方向乘以相对 SPY 收益。按入场日等权，至少 60 个合格日期才提供区块区间。登记前、提交晚于参考收盘、重复、结果缺失分别识别。没有真实到期结果就保持空值，不自动替换生产模型。
- **模拟比较。** 原账本、每日轮动二十分之一资金、以及同一标的集合中全部权重偏差小于 2 个百分点时略过调整的对照，共用原始模拟费率和每笔账页绑定的价格。后两者是研究假设，起始投入速度和实际风险可能不同。任何一页不能按原件复算就停止。历史费用和实际模拟账本不改写。

## 验证入口

`python -m unittest discover -s tests` 和 `node --test tests/frontend.test.cjs` 验证后端与页面。`python -m scripts.verify_research_runs` 使用一次性数据库和已有已核验行情验证并发、重试、领取及崩溃恢复，默认不调用外部模型。仅当明确需要验证真实付费 API 时追加 `--live-deepseek`，使用公开 KO 行情片段，按供应商实际用量计费。样例以本机已授权的研究库为前提。
