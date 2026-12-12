# 项目入口

Python项目现在直接位于当前根目录：market_signal/是源码，tests/是测试，data/是数据，docs/是详细资料。原outputs/market-signal-api层已展开，不再使用旧路径。面向用户的唯一开始页是README.md。

## 用户的工作方向

用统一 Web API 和可选的 Codex 研判做动态研究，边理解市场边将稳定步骤沉淀为Python/JSON小工具。普通研究不要扩成完整工程验收。按需要读取docs/RESEARCH_PLAYBOOK.md；只在扫描、规则计算或回测时读取docs/AGENT_WORKFLOW.md，不每轮重读整个项目。

- 优先复用长桥技能，按需读取一个主题及必要reference，不全量加载。插件longbridge@longbridge-skills 2.0.0已于2026-11-07验证installed=true、enabled=true，包含13个skills。
- 默认通过本项目 /v1/market-data 和 /v1/research 接口取得与冻结数据。独立 Web 不依赖 Codex 或聊天授权。本地 Codex 可以按需通过 /v1/market-data/import 汇入外部观测，再调用同一研判流程。旧 MCP 导入只用于兼容历史资料。
- 先回答具体问题，解释证据为什么影响判断；区分事实、推断、假设和固定规则结果，并给一项后续观察或反证条件。
- 局部缺失局部标记。blocked_data阻止实时入场/仓位，不阻止讨论带真实日期的历史结构、商业逻辑和待验证假设。quality/trend/rebound只是可调用的规则视角。
- 重复出现、输入输出明确且有复用价值的步骤才脚本化。保留Python/FastAPI/JSON；暂不新建agent loop或改写语言。仅文档或目录说明改动不需要重跑全部回测。
- 普通问题默认少量取数，深度预算在采集前说明；只有要求全面扫描时才全量分页。没有符合条件的股票可以返回空名单。

## 必须保留的边界

- 仅做只读市场研究；不调用个人余额、持仓、订单、资金流水等工具，不下单、不改撤单、不转账，不执行技能附带的账户/自选股写操作。
- 不索要聊天中的密码、验证码、Token。API仅监听127.0.0.1。
- 动态股票池来自当次发现结果，不把演示名单当全市场；报告来源、时间、实际覆盖数和缺失项。
- 不修改真实时间戳绕过过期保护。as_of只用于标注清楚的历史重放，不能变成当前入场依据。
- score不是上涨概率，probability_up保持null。技能框架不等于已验证交易优势。
- VIX、CNN贪恐、长桥温度分别命名；ETF代理不是原始宏观指数，样本广度不是全市场广度。
- QLD/SOXL等每日杠杆产品保留分类、路径依赖和风险限制；未知产品不默认当普通股。
- 参数/权重变更后升级model_version并验证；不把反复使用的留出集重新称为未触碰样本外。涉及计算、时点、风险的代码变更需要有意义的验证。

## 本地使用与数据位置

已有解释器是work/market-signal-venv/Scripts/python.exe，备用位置为.venv/Scripts/python.exe；research.cmd自动选择。PowerShell曾有CET启动错误，可用cmd调用Python。

- 冻结快照：data/snapshots/2026-11-06/；原示例：data/examples/2026-11-06/；原回测：data/backtests/2026-11-06/。
- 接手核验与新MCP数据：data/runs/2026-11-07/。以后按日期放一轮研究，普通问答不强制落盘。
- 显式导入默认写data/current_snapshot.json；没有当前文件时，默认加载冻结演示快照并执行时效检查。不覆盖冻结历史。
- scripts/为工程验证入口，从根目录用python -m scripts.verify_http或python -m scripts.verify_acceptance运行。日常研究不要求启动API或执行这些脚本。
- work/是环境和临时产物。目录搬移的哈希清单及原入口文档在work/organization/。
