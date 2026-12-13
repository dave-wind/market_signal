# 板块情报和飞书消息

[项目入口](../README.md) · [板块情报](http://127.0.0.1:8767/history?mode=briefings) · [API](http://127.0.0.1:8767/docs)

## 群里会看到什么

每张飞书卡片是一份独立简报。开头给出美股市场判断与 SPY、QQQ，当日 VIX 有可靠同日观测时显示指数水平或点数变动。随后显示行业 ETF 中的相对强弱、重点消息、六个专题的方向、对应价格表现与可能受影响的标的。结尾给风险、下次观察、可用日历、来源和简报编号。假期与休市期间标记上次常规收盘的真实日期，不把它当盘中新价格。颜色区分发布阶段，文字和箭头表示利好、利空、分歧、中性或待核实。标题线索不能替代原文或经营数据。

主题范围来自 [sector_briefings.json](../config/sector_briefings.json)，当前配置为半导体（SOXX）、AI 算力（NVDA、AMD）、电力能源（GRID、NLR）、机器人（BOTZ）、加密资产（IBIT、ETHA）、农业与极端气候（MOO）。多标的是等权样本。IBIT 和 ETHA 使用美股交易时段，不能替代全天候的加密现货行情。11 个行业 ETF 使用 [rating_sectors.json](../config/rating_sectors.json)。股票只是研究对象，不能把列表理解为买卖建议。

## 自动运行

| 生成阶段 | 纽约正常交易日 | 北京冬令时 | 北京夏令时 |
|---|---|---|---|
| 盘前 | 08:30 | 21:30 | 20:30 |
| 盘中 | 11:30 | 次日 00:30 | 23:30 |
| 尾盘 | 15:30 | 次日 04:30 | 次日 03:30 |
| 收盘 | 16:15 | 次日 05:15 | 次日 04:15 |
| 周末展望 | 周六 10:00 | 周六 23:00 | 周六 22:00 |

这些时间为开始生成的时刻。按 XNYS 交易日历跳过休市日，盘前取开盘前 60 分钟、盘中为开盘后 120 分钟、尾盘为收盘前 30 分钟、收盘版为收盘后 15 分钟。提前收盘相应平移。队列、新闻延迟、模型和网络会影响实际到达时间。机器离线超过有效窗口时不补发过期结论。

后台全天扫描长桥主题搜索。每轮六个主题查询，农业另加一个轮换查询，失败的查询最多重试一次，每个最多 20 条标题，最多两路并发，目标间隔 120 秒。按关键词筛选和标题去重，首次启动不把已有新闻当新消息。日常简报每个主题取最近 24 小时最多四条，周末取近七日可见记录，触发事件另保留。近期原始线索最多保留 400 条用于滚动匹配。未检索到、延迟返回、标题不完整或没有配置关键词的消息可能漏报。页面的 24 小时、7 天、30 天统计使用实际完成的模型简报，去除重复快照，最多覆盖最近 500 份，样本不足不回填。

近 30 分钟出现重要关键词时，程序筛掉明显传闻、回顾和重复内容，加入优先队列。每个主题冷却 60 分钟，按纽约日最多四次快讯候选研判。模型还须确认直接相关且重要，引用触发标题才会自动发快讯。目标为五分钟内启动研判，不保证五分钟内送达。快速通道由 DeepSeek 生成，符合条件的快讯在原系统处于 Codex 模式且 codex_review 开启时会另外发起独立复核。复核不等待、不重复推群，也不会修改原评级。

## 农业与极端气候

本专题与原正式评级和 11 行业同覆盖实验独立。模型简报使用 `market-digest/1.2`，新增农业部分仍在原有一次综合任务中完成。农业观测通过板块情报后台自动归档，打开网页只读取数据。暂停简报也会暂停本专题采集。

| 数据 | 范围与时间口径 |
|---|---|
| [NOAA CPC](https://www.cpc.ncep.noaa.gov/products/predictions/610day/fxus06.html) | 每两小时检查。6–10 日、8–14 日气温和降水相对常年类别，仅采样 IA、IL、NE、KS、ND。展望随日期滚动，偏暖不能等同于热灾。超过 48 小时标旧。 |
| [USDM](https://droughtmonitor.unl.edu/DmData/DataDownload/WebServiceInfo.aspx) | 每十二小时检查。传统累计面积口径，D2 及以上占全州面积比例包含更重等级。只对照恰好七天前同州同口径，缺州或缺周不填零。不能推断相同比例的农田受损。 |
| [USDA NASS](https://esmis.nal.usda.gov/publication/crop-progress) | 每六小时检查作物周报。区分进度和优良率，报告样本州数独立于五州气象样本。生长季结束后保留历史资料，不向模型提供为当期长势。 |
| [USDA WASDE](https://www.usda.gov/oce/commodity-markets/wasde) | 每六小时检查供需月报。美国玉米、大豆、小麦的单产，产量、用量、期末库存和库存用量比。同一市场年度才计算预测修订，跨年无可比值时留空。 |

气象和农业来源以服务端实际读取的内容为准。用户可查看原文入口、时间和归档号，来源页面会继续更新。源格式、网络或日期异常可沿用旧值供回看，刷新失败或过期时不作为新研判依据。干旱图、周报和月报最多分别使用 12、14、45 天。外部资料不产生单独的自动模型调用或推送。

长桥每轮搜索“农产品”，补充查询轮换玉米、大豆、小麦、农业、干旱、化肥。过滤农业银行、人事任命等无关线索。预报和猜测不单独触发农业快讯，具体产量下修、灾损和出口限制需经模型核对标题。新闻覆盖数不等于事件数。

### 观察对象

- 企业股票用 [MOO](https://www.vaneck.com/us/en/investments/agribusiness-etf-moo/) 作全球产业链参照。另列 NTR、MOS、CF、CTVA、VYLR、DE、ADM、VMI 和 TSN 九家公司。它们是固定环节样本，不按收入加权。[Corteva 分拆公告](https://www.corteva.com/uk/news-and-resources/Corteva-Begins-New-Chapter.html)及 [SEC 文件](https://www.sec.gov/Archives/edgar/data/1755672/000119312526391369/d71834d8k.htm) 确认 2026-10-01 起应分开看植保和种子业务。旧版 1.0 中 CTVA 的合并标签仅供追溯，1.1 起单列 VYLR。
- [DBA](https://www.invesco.com/us/en/financial-products/etfs/invesco-db-agriculture-fund.html)、[CORN](https://teucrium.com/corn)、[SOYB](https://teucrium.com/soyb)、[WEAT](https://teucrium.com/weat) 分别对应综合农产品、玉米、大豆和小麦期货基金。换月、费用和合约期限会影响基金表现，不能直接作为现货。五个基金在收盘核验中保留原价和复权口径。九家公司不参与该五项成绩。

### 使用与计分

在板块页点击“用这版资料复核”，或向 `POST /v1/research/analyze` 提交 `{"question":{"operation":"agriculture_review","data_revision":17798}}`。先核对日期和资料，再按统一流程提交给当前模型。编号只是本机历史示例。独立复核、快讯、周末和人工简报不计入收盘成绩。旧简报展示原来的主题，选择历史简报时不会叠加新的天气。

`agriculture-outcomes/1.0` 对最近 120 份含农业的收盘简报按纽约日取首份合格答卷，入库须在当天结束前。下一常规收盘起算，第 1、5 日诊断，第 20 日验证。MOO 相对 SPY，其余四个看基金自身。使用到期日核验版的完整前复权路径，争议收益和缺失价格不计分。返回价格版本，后续价格复核可能使结果发生变化。按模型、提示版本和产品分别统计。两边均有方向且收益非零才比较与冻结 20 日动量的命中差。中性、待核实和未到期分列。统计只描述本专题答卷表现，不能证明天气信息的独立增益。

## 接口

只在本机 127.0.0.1:8767 调用，不需要在命令里填写任何机器人地址。

| HTTP 请求 | 用途 |
|---|---|
| GET /v1/research/agriculture | 最新农业观测。加 revision 固定版本。CLI 支持 `research.cmd research agriculture --revision 17798` |
| GET /v1/research/agriculture/validation | 农业收盘答卷与 1、5、20 日结果。CLI 使用 `research.cmd research agri-validation` |
| GET /v1/research/briefings | 运行状态、扫描覆盖、北京时间换算所需的带时区日程、最近任务和回执 |
| GET /v1/research/sector-news | 按主题查看最近标题和三个时间窗口的方向记录 |
| POST /v1/research/briefings | 创建综合研判，默认只生成。加 ?push=true 则在成功后投递 |
| GET /v1/analysis-jobs/{job_id} | 查询任务状态和 result_revision |
| GET /v1/research/briefings/{revision} | 冻结输入、模型研判、预览和发送回执 |
| POST /v1/research/feishu/push | 发送已有简报。可指定 revision，设置 dry_run 为 true 仅预览。无正文时取最新一份 |

Windows 命令提示符示例。前两行只读，第三行会产生模型费用并向已配置的群推送。最后一行示范按版本预览。

```bat
research.cmd research briefings
research.cmd research preview-feishu --revision 16870
curl.exe -X POST "http://127.0.0.1:8767/v1/research/briefings?push=true"
curl.exe -X POST "http://127.0.0.1:8767/v1/research/feishu/push" -H "Content-Type: application/json" -d "{\"revision\":16870,\"dry_run\":true}"
```

已生成的简报无需再次调用模型，可运行 `research.cmd research push-feishu --revision 版本号`。手动任务按 15 分钟窗口去重。自动生成按交易日及阶段去重。简报生成成功、飞书接收、群成员已阅读是三个不同状态。收到 sent 只表示机器人接口接受，重复发送同一版会返回已有回执。定时简报推送有效期为证据截止后 60 分钟，快讯为 15 分钟。

## 配置与故障处理

- `enabled` 控制专题采集和自动调度，`auto_push` 控制定时推送，`codex_review` 控制重大事件独立复核。这三个设置位于专题 JSON，后台循环会重读。停用自动投递后请核对已入队的人工投递及重试任务。
- 本机 `config/feishu.local.json` 已在版本控制中排除。当前地址以 Windows DPAPI 绑定当前系统用户。也可通过运行环境中的 `MARKET_SIGNAL_FEISHU_WEBHOOK` 和可选的 `MARKET_SIGNAL_FEISHU_SECRET` 配置地址及签名密钥。切换用户或迁移机器需重新配置。接口拒绝请求体覆盖目标地址。未配置时允许预览、不投递。不要在聊天、命令行参数或文档中复制有效密钥。
- 采用[飞书自定义机器人](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot)的 interactive 卡片。若群启用关键词，请使本机 keyword 与群要求匹配。若群启用签名，按时间戳和 signing_secret 生成一次性签名，仅在发送时使用。卡片体积限制为 19,500 字节，拒绝跳转。HTTP 成功且业务码为零才记 sent。连接阶段失败、限流分别进入退避，最多三次。请求可能已送达但未获有效回执时标记 uncertain，先人工检查群消息，不盲目重发。
- 研究服务运行时无需打开网页。Windows 现有登录任务负责本机启动。默认 8767 端口的已配置服务会启动一个只监视本进程的守护程序，异常退出后等 45 秒，若端口已被占用则退出。15 分钟内最多恢复三次。正常退出不会自动重启。创建 `work/pause-service-recovery` 可暂停恢复，移除后下次启动重新启用。查看 `work/research-watch.log` 可核对守护进程。电脑关机、休眠、注销、断网、数据库故障、尚未登录或进程卡死仍会影响运行。守护程序不操作系统电源设置。
- [隔离验证](../scripts/verify_sector_delivery.py)使用一次性数据库、回放的模型答复和本地接收桩，验证并发、定时入队、自动投递和重复投递。运行 `python -m scripts.verify_sector_delivery` 不会向真实群发送测试消息。

## Dave 群问答和应用机器人补发

在已配置的飞书群中，从提及列表选择 **@dave**。只发提及、输入“帮助”或问“你能做什么”即可看菜单。通常每 10 秒检查，连续提问时每 3 秒检查，回复附在原消息下。必须实际提及应用机器人，且提及名或正文含独立的 dave 关键词，大小写均可。普通聊天、机器人消息、撤回内容和其他群不触发回复。一次可问最多三个问题，用问号、分号或换行分隔，合并成一张卡片。

| 可以这样问 | 回复范围 |
|---|---|
| 近 10 天行业评级、苹果和特斯拉近两周评级变化、最近 5 个交易日全部评级矩阵 | 与网站同源的分页表格。按纽约日期取最后一版，横线表示无记录，问号表示资料不足 |
| 英伟达最近 20 个交易日走势、苹果和特斯拉近一个月股价走势 | 区间涨跌曲线。按相同日期的前复权常规收盘计算，首个收盘为零，单标的默认附 SPY 参照 |
| 大盘最近怎么样？苹果和特斯拉谁更强？ | 冻结评级、反证条件或同一版的相对表现。比较最多五个代码 |
| NVDA 现在多少钱？英伟达财报和估值 | 只读最新成交及时段，或原评级中的已披露财务指标、估值和预期 |
| TSLA 短线趋势、苹果评级历史、苹果 #15631 | 短线观察、最近评级变化或指定版本。可按纽约日期查，如“苹果 2026-12-11” |
| 哪些行业强？半导体新闻、农业天气、比特币 | 行业矩阵、已采集标题、农业资料或加密现货时点 |
| 这周经济日历、宏观利率、下次推送 | 经济发布、金融条件和交易所日程。显示时间按卡片标注 |
| 模拟组合净值、模型验证、行业实验 | 本地模拟与已观察样本，保留未到期与缺失状态 |

**群里默认使用原生 JSON 卡片。** 评级矩阵和标的比较使用[飞书表格](https://open.feishu.cn/document/feishu-cards/card-components/content-components/table)，固定首列，每页最多五行，日期由近到远。少数标的或长区间会把日期放在行上。大表优先保留每个数字和缺口，必要时取消彩色标签。走势使用[飞书折线图](https://open.feishu.cn/document/feishu-cards/card-components/content-components/chart)，可点开查看。客户端若提示升级，仍可读卡片中的摘要。普通单股评级默认只发文字。多个问题合并后若超出大小预算，会保留对应摘要，不拆成多条消息。

**图表口径**　可以用自然日、交易日、周或起止日期，最多 60 日。走势只使用同一价格核验版本，缺少收盘、存在隔离日期或跨日争议时会排除相应序列。需要位图时，可在提问中明确加“发图片”或“PNG”。只有这时才使用 Pillow 生成图片并调用[飞书图片接口](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/image/create)。图片上传失败时改用原生表格或折线图。

问答使用固定的只读查询。无法识别的问题会给出提问建议。没有开放任意 SQL、文件、提示词、远程网址或模型任务入口。行情与日历按需使用现有公开数据源，群聊原文不送入推理模型。历史列表只处理指定群的普通文本与富文本消息。轮询进度保存在本机 `work/feishu-questions.json`，只记录群标识摘要、时间和统计。首次上线从启用时开始。每次回复后两分钟内加快轮询，失败时退避 30 至 300 秒。断线后最多回看 30 分钟，按消息标识摘要和数据库回执去重。

**部署配置**　在受保护的 `config/feishu.local.json` 中保留 `webhook_url`、`signing_secret` 和 `keyword`。可同时填写同一群的 `app_id`、`app_secret`、`chat_id`。设置 `dave_enabled` 为 true 开启问答，设置 `news_review_push` 为 true 开启新完成的个股新闻复评通知。这两项默认关闭。使用环境变量覆盖 Webhook 时不关联文件中的应用与群。不要把这些凭据放到通用配置或提交至 Git。

- 计划简报与重大事件按原日历和预算执行。个股通知只取近 15 分钟内完成且有对应新闻证据的复评，按评级版本去重。上述自动投递由 `enabled` 和 `auto_push` 控制，群问答独立开关。
- 推送先用 Webhook。连接失败、明确拒绝或限流时，应用机器人在原投递锁内补发至指定群。超时未获回执、服务器错误、响应不明确或发送中断均保留待核实状态，不自动补发。问答使用应用机器人的原消息回复接口。
- 应用需启用机器人并加入目标群。核对[会话历史接口](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/list)所需的群消息读取权限。遇到 230027 时核实 `im:message.group_msg` 已审核并发布。按[应用鉴权](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/authentication-management/access-token/tenant_access_token)、[群消息发送](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create)和[回复消息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/reply)检查配置。
- [板块情报](http://127.0.0.1:8767/history?mode=briefings)可看上次检查与答复数。接口 `GET /v1/research/briefings` 的 `dave`、`app_fallback`、`news_review_push` 字段只提供运行状态，不包含应用或群凭据。
