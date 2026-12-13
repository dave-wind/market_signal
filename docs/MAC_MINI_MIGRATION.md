# Windows → Mac mini 完整移植手册

**适用版本　2026-12-12 · 研究复核 4.1**　｜　[返回 README](../README.md)　｜　[4.1 核验方法](RESEARCH_41.md)　｜　[板块情报](SECTOR_BRIEFINGS.md)　｜　[行情与研判 API](MARKET_API.md)

**代码从 [GitHub master](https://github.com/dave-wind/market_signal/tree/master) 获取，数据走私下传输包，密钥由你单独带到 Mac。** Git 不包含 MySQL 中的评级、首次入库时间、实验登记、模拟账页和投递去重记录。正式切换前按第 3 节在 Windows 生成一次最新数据包。不要直接复制 MySQL 数据目录。

> **给 Mac 上接手的 Codex**  
> 先读本手册、根目录 AGENTS.md 和 README.md。识别当前处于准备、离线恢复、上线还是回退阶段。先检查现有目录和数据库，不覆盖任何已经存在的目标。用户亲自转移私有文件、完成本机登录和输入凭据。可以在 Mac 先完成环境检查，缺最终包时明确列出缺项。拿到最终包后依次核对完整性、空库恢复、原始数据指纹、归档、行情和服务。Windows 停写确认前不启动第二套采集或任务执行器。任何输出只报告状态和脱敏统计。不得读出密钥、发送消息、操作券商账户或补造历史时点。按第 10 节交付验证结果。

**推荐顺序**　[数据与脚本清单](#data-checklist) → [密钥清单](#config-checklist) → [Mac 试装](#step-1) → [旧机导出](#step-3) → [恢复数据库](#step-4) → [配置与授权](#step-5) → [离线核验](#step-6) → [自启与验收](#step-7) → [维护和回退](#step-9)

<a id="data-checklist"></a>

## 出发前核对数据与数据库脚本

**实际要私下传到 Mac 的业务数据是一个目录、五个文件。** 它在 Windows 项目目录的上一级生成，路径为 `E:\quant\market-signal-transfer-<UTC>\`。目录里的文件必须来自同一次停写导出。两个私有 JSON 和飞书凭据另按[密钥清单](#config-checklist)处理。

| 核对 | 文件 | 用途 |
|---|---|---|
| □ | `quant.sql` | 源库 `quant` 的项目表结构和全量表数据。包含评级原文和版本、观测、任务、新闻事实、关注名单、实验登记、验证、模拟账本与投递回执。 |
| □ | `data.tar.gz` | 整个 `data/` 目录，跳过 Python 缓存。包含 `snapshots/`、`runs/`、`archives/resources/` 的 ZIP 原件、`examples/`、`backtests/` 和存在时的 `current_snapshot.json`。解包后不必再复制一份 data。 |
| □ | `source.json` | 每张表的行数、内容摘要、下一自增值、排序规则和关键历史记录。 |
| □ | `GIT_COMMIT` | 生成数据包时的源码提交号。Mac 恢复前按此选择代码版本。 |
| □ | `SHA256SUMS` | 上述四项的传输校验和。另通过可信渠道核对清单自身的摘要。 |

**随 Git 获取的数据库工具**

| 阶段 | 文件 | 执行方式 |
|---|---|---|
| Windows 导出 | [export_mac.py](../export_mac.py) | 按第 3 节停写后执行，保持 MySQL 运行。脚本调用 `mysqldump`，同时打包 data。 |
| 两端核对 | [dbcheck.py](../dbcheck.py) | 导出和恢复脚本自动调用。第 6 节在首次启动前再次比对。 |
| Mac 建库与恢复 | [scripts/restore_mac_db.sh](../scripts/restore_mac_db.sh) | 先按第 4 节解出 data，再执行一次。创建 `quantmac` 和专用用户，导入 `quant.sql`，验证后生成数据库连接配置。 |
| 结构及关联校验 | [db_schema.py](../market_signal/db_schema.py)、[db_migration.py](../market_signal/db_migration.py)、[research_db.py](../market_signal/research_db.py) | 供恢复脚本使用，检查项目表和逻辑引用。 |
| 建表定义 | [scripts/sql/](../scripts/sql/) | 八份 SQL 均纳入 Git，供校验和新库初始化使用。恢复历史时由 `quant.sql` 建表，不要预先逐个执行这些文件或运行 `db init`。 |

八份建表文件为 `research_v1.sql`、`research_resource.sql`、`research_observation.sql`、`research_events.sql`、`research_jobs.sql`、`research_watchlist.sql`、`rating_history.sql`、`schema_migration.sql`。

**留在 Windows 直至导出成功并完成回退观察**　原 MySQL 库、`work/local_research_runtime.py`、Windows 本机凭据、`config/database.json`、MySQL 客户端和原用户的导出权限。这个本机辅助脚本不在 Git 里，单独克隆仓库无法复原旧机的授权环境。Mac 恢复不依赖它。旧的 `work/db-backups/` 只用于回退，不代替新导出。Mac 的启动包装器和 LaunchAgent 按第 6、7 节生成，不复制 Windows 的 work 目录。

2026-12-12 只读核对时，源库有 19 张 InnoDB 表、60 份评级，14 项逻辑引用检查均无孤立记录。磁盘有两份归档 ZIP。验收时对照最终包的实际内容，不能把这次盘点当作已导出或已恢复的证明。

<a id="config-checklist"></a>

## 出发前核对配置与密钥

**保持当前功能时，单独携带两个文件，另备飞书机器人的 Webhook。** 2026-12-12 盘点时，本机 `config/` 有 22 个 JSON，17 个由 Git 管理，另外 5 个的处理方式如下。数据导出工具不打包 `config/`。只从旧机私下传输前两项，不要用旧目录覆盖 Mac 上的整个 `config/`。

| Windows 文件 | 自己要准备什么 | Mac 上的操作 |
|---|---|---|
| `config/agent.json` | **单独带走**。DeepSeek 的 `api_key`、`model`、`base_url` | 第 5.1 节放回原相对路径。即使正式评级使用 Codex，六主题简报也会单独调用 DeepSeek。 |
| `config/futu.json` | **单独带走**。`FUTU_API_KEY` 和 Ed25519 私钥 `FUTU_SECRET` | 第 5.1 节放回原相对路径。保留原有 PEM 换行或 Base64 DER 编码，避免手动重排私钥。 |
| `config/feishu.local.json` | **留在 Windows**。从机器人管理端准备 Webhook，若启用签名再准备签名密钥。核对群的关键词要求。 | 用第 5.2 节的隐藏输入设置 `MARKET_SIGNAL_FEISHU_WEBHOOK`。签名对应 `MARKET_SIGNAL_FEISHU_SECRET`。切换当天可在旧机[简报状态](http://127.0.0.1:8767/v1/research/briefings)核对 `signature_enabled`。 |
| `config/analysis.json` | **在 Mac 重建**。记住正式分析模式，原机为 `codex`。 | 第 5.1 节设置 `mode` 和 Mac 可接管的 `codex_thread`。会话 UUID 是绑定标识。当前 Codex 路径使用本机登录，无需另备 OpenAI API Key。 |
| `config/database.json` | **在 Mac 生成**。原文件只存 `host`、`port`、`database`、`user`。 | 准备目标机 MySQL 管理员登录权限。第 4 节恢复脚本生成新服务用户和此文件，口令另存 `~/.config/market-signal/db-password`。旧机 DPAPI 和 `ms_export` 登录路径留在旧机。 |

**配置文件以外的授权**

- 长桥当前使用 `terminal_api`，本机未发现 `config/longbridge.local.json`。Mac 上由运行服务的用户执行 `longbridge auth login`。按此方案不用准备 App Key、App Secret 或 Access Token。第 5 节列出切换到 SDK 时才需要的三项变量。
- 保留 Codex 模式时，登录 Mac 的 Codex，确认 CLI 能访问目标会话。若改用 DeepSeek 独立模式，不用迁移聊天绑定，正式评级版本和实验范围随之改变。
- 新增农业模块使用公开的 NOAA、USDM、USDA 和 ESMIS 资料及原长桥行情，当前实现无需额外天气 Key。
- 若旧机采用环境变量覆盖文件，请以实际生效的凭据为准。第 5.2 节的 `service-env.json` 供启动包装器读取，放在项目目录外。仓库不自动加载 `.env`。在终端临时设置的变量不保证被登录服务继承。

**随 Git 获取的 17 个通用 JSON**

| 用途 | `config/` 下的文件 |
|---|---|
| 行情、日历与采集 | `market_context.json`、`economic_calendar.json`、`macro_collector.json`、`macro_series.json`、`observation.json` |
| 行业、专题与短线监测 | `rating_sectors.json`、`sectors.json`、`sector_briefings.json`、`turning_points.json`、`macro_topics.json` |
| 研究方法与核验依据 | `factor_research.json`、`research_methods.json`、`ici_reviewed.json`、`verified_corporate_actions.json` |
| 任务、实验与验证 | `research_jobs.json`、`research_v4.json`、`validation.json` |

这些文件会随代码提交，不能放私钥、Webhook、数据库口令或会话标识。特别注意 `sector_briefings.json` 只设主题、调度与推送开关。第 5.1 节会暂时关闭这些开关，第 8.3 节再按原计划恢复。更新代码前用 `git status --short -- config` 检查本机改动，不要把迁移期间的临时开关提交到远端。

## 0　先决定搬什么

| 阶段 | Windows | Mac mini | 完成条件 |
|---|---|---|---|
| 准备 | 继续运行 | 试装环境、下载依赖、长桥和 Codex 本机登录 | 工具齐备，不连接 Windows 生产库 |
| 切换 | 停项目写入、保留 MySQL，生成最终包 | 只接收文件 | 源端无写入进程，五个传输文件齐全 |
| 离线恢复 | 保持停写 | 解压、新建空库、导入、比对 | 所有表与关键记录一致，归档可读 |
| 上线 | 旧启动项保持禁用 | 先启动 API，验证后恢复已授权的自动能力 | 仅一套服务接收任务 |
| 观察 | 保留原机和最终包 | 检查下次真实收盘、重启和断电恢复 | 分开记录迁移验收与后续市场验收 |

**本机盘点供对照，最终以实际停写清单为准。** 源目录为 `E:\quant\market_signal`，主解释器为 `D:\miniforge3\envs\quant\python.exe`，备用为 `work\market-signal-venv\Scripts\python.exe`。源库为本机 TCP 3306 上的 `quant`，MySQL 8.0.45，19 张 `msr_v1_*` 表，60 份评级。两份磁盘 ZIP 位于 `data/archives/resources/`。本次看到 8767 API、内置 job-worker、Windows 自动恢复进程和计划任务 `MarketSignal-LocalCollector`。旧的 `work/observation_status.json` 存在，但盘点时没有发现独立观察进程。

| 资料 | 如何迁移 |
|---|---|
| 源码和界面 | `market_signal/` 含静态文件。`scripts/` 含 SQL 和恢复脚本。`tests/` 含前端和后端测试。保留 `docs/`、`README.md`、`AGENTS.md`、`plan.md`、依赖文件及根目录的 `dbcheck.py`、`export_mac.py`。 |
| 研究数据 | **完整复制 `data/`**，包含原快照、回测、按日研究、历史导入及磁盘归档。只拿数据库无法恢复 ZIP。 |
| 配置 | 通用 JSON 跟随 Git。你单独携带 `config/agent.json` 和 `config/futu.json` 或等效密钥。`database.json` 由 Mac 恢复脚本生成，`analysis.json` 绑定新机。Windows DPAPI 文件留在原机。 |
| 必须在 Mac 重建 | Python venv、MySQL 服务用户、长桥终端授权、Codex 登录与会话绑定、飞书凭据、登录自启与日志目录。 |
| 只留在源机 | `work/`、`.venv/`、Windows EXE、DPAPI 密文、PID、锁、旧日志及备份。保留 `work/local_research_runtime.py` 与原 Windows 用户环境直至最终导出和回退窗口结束。 |

**迁移默认方案。** 保留 Codex 正式评级 `us-ratings/3.4.0`、长桥 `terminal_api`，独立板块简报仍按原配置使用 DeepSeek。计划改为独立 DeepSeek Web 时，正式评级变为 `us-ratings/3.2.4`，其新增样本、自动实验、登记和验收口径可能变化。迁机期间建议先保持原模式。4.1 是复核层，联合研判任务仍可显示 `research/4.0.0`。不要用 `/health` 的规则版本判断正式评级版本。

<a id="step-1"></a>

## 1　Mac 先装软件，Windows 暂不停机

以下默认使用专用普通用户、Apple Silicon 和本机 MySQL。所有 Mac 命令都在同一用户的终端执行。先运行 `/bin/bash`，以下 Bash 代码块按阶段执行。某一步非零退出先解决，重新打开终端时重新执行环境变量块。路径可改，后续命令使用同一组变量。

```bash
set -euo pipefail
umask 077
export APP="$HOME/Services/market_signal"
export BUNDLE="$HOME/Transfers/market-signal-final"
export PRIVATE="$HOME/.config/market-signal"
export STAGE="$HOME/Transfers/market-signal-stage"
export DOMAIN="gui/$(id -u)"
export AGENTS="$HOME/Library/LaunchAgents"
sw_vers
uname -m
df -h "$HOME"
xcode-select -p
```

若缺 Command Line Tools，执行 `xcode-select --install` 并等安装结束。依照 [Homebrew 官方安装指引](https://docs.brew.sh/Installation) 安装 Homebrew 和完成 shell 初始化。Apple Silicon 通常是 `/opt/homebrew`，Intel 通常是 `/usr/local`。用原生架构工具，避免 Rosetta 的 x86_64 Python 与 arm64 库混装。旧 Intel 机先确认当前 macOS 和软件包支持情况。预留空间给项目、未压缩 SQL、导入库、索引、日志及回退包，建议至少为当前数据库分配空间预留数倍余量。

```bash
if [ -x /opt/homebrew/bin/brew ]; then eval "$(/opt/homebrew/bin/brew shellenv)"; fi
command -v brew
brew install python@3.12 node
export PATH="$(brew --prefix python@3.12)/bin:$HOME/.local/bin:$PATH"
python3.12 -c 'import platform,sys; print(sys.version, platform.machine())'
node --version
brew services list
lsof -nP -iTCP:3306 -sTCP:LISTEN || true
lsof -nP -iTCP:8767 -sTCP:LISTEN || true
```

推荐 [Python 3.12](https://formulae.brew.sh/formula/python@3.12)，它也是本项目备用环境已验证的系列。长桥 SDK 5.7.0 在 [PyPI 文件清单](https://pypi.org/project/longbridge/5.7.0/#files) 有 CPython 3.12 的 Mac arm64 和 x86_64 包。虚拟环境需要在目标目录重建，参见 [Python venv 文档](https://docs.python.org/3/library/venv.html)。

### 1.1　准备 MySQL

如果 3306 已被占用，先确认是哪一套实例及其数据目录，跳过新装步骤。不要将 Homebrew MySQL 指向其他版本或其他项目的现有数据目录。全新安装优先使用 [MySQL 8.4 LTS](https://formulae.brew.sh/formula/mysql@8.4)。[8.0 配方](https://formulae.brew.sh/formula/mysql@8.0) 已标为 deprecated。[Oracle 升级路径](https://dev.mysql.com/doc/refman/8.4/en/upgrade-paths.html) 支持 8.0 到 8.4 的逻辑导入。这台 Windows 只做过 8.0 同版本恢复演练，跨版本需在目标机实际复核。

```bash
# 只在确认是全新 MySQL 环境时执行这一段
brew install mysql@8.4
export PATH="$(brew --prefix mysql@8.4)/bin:$PATH"
brew services start mysql@8.4
mysql_secure_installation
```

设置本机管理员登录路径。已有实例请先把对应版本的 MySQL 客户端目录加入 PATH。登录路径仅供导入和备份，服务使用独立用户。执行 `--password` 后由工具交互询问。[MySQL 登录路径说明](https://dev.mysql.com/doc/refman/8.4/en/mysql-config-editor.html)

```bash
command -v mysql mysql_config_editor mysqldump
mysql_config_editor set --login-path=ms_admin --host=127.0.0.1 --port=3306 --user=root --password
mysql --login-path=ms_admin --protocol=TCP -h127.0.0.1 -P3306 -e \
 'SELECT VERSION(),@@port,@@lower_case_table_names,@@max_allowed_packet;
  SHOW DATABASES LIKE "quantmac";
  SELECT COUNT(*) AS existing_user FROM mysql.user WHERE User="msr_mac";
  SHOW VARIABLES LIKE "validate_password%";'
```

目标必须能通过本机 TCP 登录，`existing_user=0`，且 `$PRIVATE/db-password` 和 `config/database.json` 不存在。默认由恢复脚本创建 `quantmac`。已专门预建空库的情况见第 4.1 节。检查 MySQL 只对本机开放，兼顾 3306 和可选的 33060。若密码策略强制包含多类字符，在第 4 节导入前先按该节处理。不要削弱已有服务器的密码策略。

### 1.2　从 GitHub 提前试装

先在独立目录准备依赖。试装不需要密钥。需要私有快照的完整测试放在第 6 节执行。若不提前试装，可直接跳到第 2 节，正式环境再在线安装。

```bash
git clone --branch master https://github.com/dave-wind/market_signal.git "$STAGE"
cd "$STAGE"
test -f market_signal/api.py
test -f requirements-lock.txt
test ! -e .venv-mac-test
python3.12 -m venv .venv-mac-test
mkdir -p "$PRIVATE/wheels"
.venv-mac-test/bin/python -m pip download --only-binary=:all: -r requirements-lock.txt -d "$PRIVATE/wheels"
.venv-mac-test/bin/python -m pip install --no-index --find-links "$PRIVATE/wheels" -r requirements-lock.txt
.venv-mac-test/bin/python -m pip check
.venv-mac-test/bin/python -B -m unittest discover -s tests -p test_diagnostics41.py
node --test tests/frontend.test.cjs
```

若下载失败，先核对 Python 与系统架构、网络、索引和具体缺的版本。若仅缺预编译包，可在试装环境用 `pip wheel -r requirements-lock.txt -w "$PRIVATE/wheels"` 尝试按锁定版本构建。不要在切换时直接删掉版本约束。只有试装已成功或已确认等效环境可用，才安排最终停机。

## 2　提前恢复本机授权

长桥终端通道需要独立的 CLI。安装命令和登录流程可核对 [长桥官方终端说明](https://github.com/longbridge/longbridge-terminal)。Windows 当时使用 0.32.0，Mac 以实际装到的版本及命令支持情况为准。

```bash
brew install --cask longbridge/tap/longbridge-terminal
command -v longbridge
longbridge --version
longbridge auth login
longbridge serve --help >/dev/null
longbridge quote SPY.US --format json >/dev/null
```

已有 CLI 时跳过安装。用将来运行服务的同一 Mac 用户完成浏览器授权，CLI 必须支持 `serve`，项目通过该命令保留交易时间。只验证只读行情。不要访问账户、持仓、订单、资金或模拟交易身份。客户端权限、API 权限和期权权限分别核对。

保留 Codex 模式时安装和登录 Mac 上的 Codex，打开项目，在目标机确认可用会话的 UUID。若应用内置 CLI 未在 PATH 中，将实际可执行文件的目录加入终端 PATH。先验证下列能力。

```bash
command -v codex
codex --version
codex queue --help
codex app-server --help
```

Windows 检查时 CLI 为 0.177.1。项目需要 `queue --thread … --message … --resume`，隔离实验还需要 `app-server --stdio`。按 [Codex CLI 说明](https://developers.openai.com/codex/cli/reference/) 验证本地服务可接收队列。命令存在不能证明旧会话能在 Mac 上恢复。只在正式授权接管后验证真实答卷。旧机 Codex 的预约、聊天、插件、MCP 与研究库是独立的，逐项检查未完成预约的时区、停止条件和唯一执行设备。独立 Web 模式跳过 Codex 登录。

<a id="step-3"></a>

## 3　Windows 生成最终切换包

**从这里起是正式切换。** 先约定维护窗口，避开正式盘前、收盘、经济发布、临期 Codex 任务和周末简报。记录离线期间可能漏掉的窗口。不能为了补缺口修改发布时间。

### 3.1　导出前，服务仍在线

本机 PowerShell 有 CET 启动问题。以下命令使用 Windows 命令提示符 `cmd.exe`。确认 `work/local_research_runtime.py`、Windows 原用户的 MySQL 授权仍可用。MySQL 客户端目录在本机已配置 PATH，换环境时以 `where` 的结果为准。

```bat
cd /d E:\quant\market_signal
set "PY=D:\miniforge3\envs\quant\python.exe"
set "BASE=http://127.0.0.1:8767"
where mysqldump
where mysql_config_editor
where mysql
"%PY%" -B -X utf8 export_mac.py --help
mysql_config_editor set --login-path=ms_export --host=127.0.0.1 --port=3306 --user=root --password
mysql --login-path=ms_export --protocol=TCP -h127.0.0.1 -P3306 quant -e "SELECT VERSION(),DATABASE(); SELECT status,COUNT(*) FROM msr_v1_analysis_job WHERE status IN ('queued','running','waiting_manual','retry_wait') GROUP BY status;"
curl.exe --noproxy 127.0.0.1 -fsS %BASE%/health
curl.exe --noproxy 127.0.0.1 -fsS %BASE%/v1/research/runtime
curl.exe --noproxy 127.0.0.1 -fsS %BASE%/v1/research/analysis-mode
schtasks /query /tn "MarketSignal-LocalCollector" /fo LIST
netstat -ano -p tcp | findstr ":8767"
```

切换前在项目根执行 `git status --short`、`git fetch origin master`，核实 `git rev-parse HEAD` 与 `git rev-parse origin/master` 一致。导出脚本会拒绝未提交的改动。不要用 `git add -f` 加入本机配置或数据。

登录路径已存在且指向正确实例时不重复设置。用导出账户查询时确认能看见所有项目表。现有 [导出脚本](../export_mac.py) 同时使用本机 Python 配置与 MySQL 登录路径，二者要指向同一台服务器的同一库。核对以下状态，可在本机保存脱敏编号和摘要。避免复制整份任务、配置或请求到聊天。

- [任务](http://127.0.0.1:8767/v1/analysis-jobs?limit=100) 和 [排期](http://127.0.0.1:8767/v1/research/rating-schedule)。上面 SQL 中活动状态应为空，尤其注意等待接管的任务。历史失败保留。
- [存储](http://127.0.0.1:8767/v1/research/storage)、[正式交付](http://127.0.0.1:8767/v1/research/stability)、[本地模拟账页](http://127.0.0.1:8767/v1/research/paper-ledger)。记录最后收盘、回执、净值、费用及对应价格版本。
- [行业登记](http://127.0.0.1:8767/v1/research/validation/opportunities)、[4.1 诊断](http://127.0.0.1:8767/v1/research/validation/diagnostics)。记录登记号、验证别名号、原报告号、已观察日期数及当前模型。
- [板块情报](http://127.0.0.1:8767/v1/research/briefings)。检查最近投递是否仍在 sending、retry_wait 或状态不明。先核对真实投递情况，避免在新机重复发送。

### 3.2　停止本项目写入，保留 MySQL

1. 记下原计划任务是启用还是禁用。仅在该任务存在且确属本项目时运行下列禁用命令。若有其他监护脚本、定时采集、外部 worker 或观察器，也逐一暂停并记下恢复方式。
2. 本项目的 `service_watch.py` 在 Windows 异常退出后可能重启 API。先在项目根创建暂停标记。已有标记须记录原状态，不能在回退时误删。
3. 从任务管理器“详细信息”开启“命令行”列，核对监听 PID、父进程、项目路径和启动命令。先让正在运行的任务结束，再正常停止项目 API 与观察器。交互前台按 Ctrl+C。后台实例按已核实的本项目 PID 停止，等待 `job-worker` 和 `service_watch` 退出。不要用映像名批量结束 Python。保留 MySQL 服务和终端授权。

```bat
cd /d E:\quant\market_signal
schtasks /change /tn "MarketSignal-LocalCollector" /disable
if not exist work\pause-service-recovery type nul > work\pause-service-recovery
type work\market-signal-server.pid
netstat -ano -p tcp | findstr ":8767"
```

完成进程停止后，等待至少一分钟，重复核对无 8767 监听、无本项目写入进程，重复活动任务 SQL。PID 文件可能过期，端口检查单独不能证明所有采集都已停止。若仍有未结束任务，优先恢复原机让其按正常协议完成。不要用 SQL 手动改任务状态。

### 3.3　创建并搬运

```bat
cd /d E:\quant\market_signal
"D:\miniforge3\envs\quant\python.exe" -B -X utf8 export_mac.py
```

成功时显示 `Private transfer ready` 和完整目录，例如 `E:\quant\market-signal-transfer-<UTC>`，它在项目的**上一级**。脚本会拒绝仍在监听的 API、非预期的源库、非项目表或导出前后数据库指纹不一致。只拿本次成功生成的目录，失败的半成品隔离处理。

| 必需文件 | 内容 |
|---|---|
| `data.tar.gz` | 只有 `data/` 树，包含研究档案、历史快照及归档 ZIP。 |
| `GIT_COMMIT` | 停写时本机与已推送 master 一致的源码提交号。 |
| `quant.sql` | MySQL 逻辑导出，含持续变化的任务、观测、实验及历史数据库。 |
| `source.json` | 逐表行数、按主键顺序的内容摘要、自增位置、排序规则和六个原始关键记录。 |
| `SHA256SUMS` | 以上四个文件的 SHA-256。 |

在可信 Windows 终端单独运行 `certutil -hashfile "实际完整路径\SHA256SUMS" SHA256`，把摘要另存用于 Mac 核对。将目录中的五个文件通过加密移动盘或私有通道原样放入 Mac 的 `$BUNDLE`。数据包排除了整个 `config/` 和应用源码，但数据库与历史研究记录仍然私密，不上传到 GitHub。

以下流程将正式版本克隆到空目录 `$APP`。如果已有 Mac 工作副本，请保留它，先比较提交号与独立修改。不要把数据解压到已经运行的项目中。

<a id="step-4"></a>

## 4　Mac 校验、解包、建环境、恢复数据库

保持服务关闭。新开终端先执行第 1 节的 Bash 环境块和 Homebrew 初始化。以下 PATH 以 Homebrew MySQL 8.4 为例，其他安装方式替换为对应 bin 目录。

```bash
export PATH="$(brew --prefix python@3.12)/bin:$(brew --prefix mysql@8.4)/bin:$(brew --prefix)/bin:$HOME/.local/bin:$PATH"
cd "$BUNDLE"
shasum -a 256 SHA256SUMS
# 先人工比对上面另存的 Windows 清单摘要，完全相同再执行以下命令
shasum -a 256 -c SHA256SUMS
test ! -e "$APP" || { echo "目标目录已存在，核对上次进度"; exit 1; }
mkdir -p "$(dirname "$APP")" "$PRIVATE"
git clone --branch master https://github.com/dave-wind/market_signal.git "$APP"
REV="$(cat "$BUNDLE/GIT_COMMIT")"
[[ "$REV" =~ ^[a-f0-9]{40}$ ]]
git -C "$APP" merge-base --is-ancestor "$REV" origin/master
if [ "$(git -C "$APP" rev-parse HEAD)" != "$REV" ]; then
  git -C "$APP" switch --detach "$REV"
fi
test "$(git -C "$APP" rev-parse HEAD)" = "$REV"
test ! -e "$APP/data"
chmod 700 "$APP" "$PRIVATE" "$BUNDLE"
python3.12 - <<'PY'
import os, tarfile
from pathlib import Path
root = Path(os.environ["APP"])
with tarfile.open("data.tar.gz", "r:gz") as a:
    members = a.getmembers()
    if not members or any(not (m.isdir() or m.isfile()) or not m.name.startswith("data/") and m.name!="data" or ".." in Path(m.name).parts or not (root/m.name).resolve().is_relative_to((root/"data").resolve()) for m in members):
        raise SystemExit("包内有异常路径或链接")
    a.extractall(root, members=members, filter="data")
PY
cd "$APP"
test -f market_signal/api.py && test -f dbcheck.py && test -f scripts/restore_mac_db.sh
mkdir -p work/logs
chmod 700 config work work/logs
chmod 600 config/*.json
for f in data/ config/agent.json config/futu.json config/database.json config/analysis.json config/feishu.local.json config/longbridge.local.json; do
  git check-ignore -q -- "$f" || { echo "未受 Git 忽略规则保护，请先核对 $f"; exit 1; }
done
python3.12 -m venv .venv
if [ -d "$PRIVATE/wheels" ]; then
  .venv/bin/python -m pip install --no-index --find-links "$PRIVATE/wheels" -r requirements-lock.txt
else
  .venv/bin/python -m pip install -r requirements-lock.txt
fi
.venv/bin/python -m pip check
.venv/bin/python -B -c 'import fastapi,pymysql,pydantic,numpy,pandas,exchange_calendars,cryptography,longbridge,pypdf; print("imports OK")'
```

保留仓库自带的 `.gitignore`。如 master 后续有更新，迁移完再安排升级。不要用 `git clean -fdx`，它会删除被忽略的业务数据和私有配置。解包采用 [Python tarfile 安全过滤](https://docs.python.org/3/library/tarfile.html#extraction-filters)。

### 4.1　恢复前检查

```bash
cd "$APP"
test ! -e "$PRIVATE/db-password"
.venv/bin/python -B - <<'PY'
from dbcheck import verify_bundle
from pathlib import Path
import os
verify_bundle(Path(os.environ["BUNDLE"]))
print("四份文件校验通过")
PY
/bin/bash -n scripts/restore_mac_db.sh
```

下一步使用 [恢复脚本](../scripts/restore_mac_db.sh) 自动核对 Git 提交号、生成符合常见复杂度要求的随机数据库口令并恢复新库。

```bash
/bin/bash scripts/restore_mac_db.sh "$BUNDLE"
```

以上命令拒绝已有 `quantmac`、`msr_mac`、数据库配置或本机口令文件。它创建 `quantmac` 和仅对该库有权限的 `msr_mac@127.0.0.1`，把服务口令放在 `$PRIVATE/db-password`，导入 SQL，校验表结构和逻辑引用，再用 [dbcheck.py](../dbcheck.py) 逐表比对。成功后才生成 Mac 副本的 `config/database.json`。不要在此前执行 `db init`。

**已专门预建空库时，两种导入命令只执行一种。** 在包含此选项的源码版本上，可用 `/bin/bash scripts/restore_mac_db.sh "$BUNDLE" --use-empty-quantmac`。该选项要求库已存在、排序规则为 `utf8mb4_0900_ai_ci`，且没有表、视图、例程、事件或触发器。服务账号和配置仍须是全新的，导入前还会复查表数。已有内容或中断过的导入现场不能用此选项继续。

**已有 Mac 原生 Conda 环境时**，用该环境的 Python 3.12 安装并检查锁定依赖，设置 `export MARKET_SIGNAL_PYTHON="$CONDA_PREFIX/bin/python"` 供恢复脚本使用。后文命令中的 `.venv/bin/python` 相应换成 `"$MARKET_SIGNAL_PYTHON"`。用同一解释器生成 LaunchAgent。生成器和包装器会沿用它的绝对路径。

**成功标志**为 `Verified tables` 与 `historical pins`，数字与这次 source.json 相同。失败时不要反复运行建库，也不要删除已有库。若已完整导入但仅最后一步失败，在第 6 节使用 `schema` 和 `fingerprint` 只读复核。若导入不完整，保留现场，换新的独立空实例或经人工核对后重新准备干净目标。Mac 首次启动后，后台会新增记录，完整指纹应在第一次启动前验完。

<a id="step-5"></a>

## 5　处理平台差异和凭据

| 能力 | Mac 应做的事 | 如何判断 |
|---|---|---|
| MySQL | 使用恢复脚本新建的服务用户。Windows 的数据库 DPAPI 只供旧机导出 | 结构与全量指纹通过 |
| 长桥 | 默认 `terminal_api`，包装器把 Mac CLI 所在目录加入 PATH，沿用当前 Mac 用户的终端授权 | `serve` 可用，项目接口返回带时间的只读行情 |
| 富途 | 沿用私下转移的 `config/futu.json`。当前接入是 Ed25519 签名 HTTP | 配置有效后仍需检查实际跨资产数据的时间与缺项 |
| DeepSeek | 私有 `config/agent.json` 或部署环境的 `DEEPSEEK_API_KEY`、`MARKET_SIGNAL_DEEPSEEK_MODEL` | 当前项目使用 deepseek-flash。配置就绪不代表调用成功 |
| Codex | 新机重新登录和绑定 UUID，同一 Mac 用户可找到 CLI | 真实接管需验证领取及完成，排队本身不能证明已研判 |
| 飞书 | Windows DPAPI 文件留作回退。Mac 使用环境变量 `MARKET_SIGNAL_FEISHU_WEBHOOK`，原机器人启用签名时同时给 `MARKET_SIGNAL_FEISHU_SECRET` | 配置显示 ready 后先用预览，真实发送另行授权 |

优先原样携带两个私有 JSON。若决定改用环境变量，请核对以下覆盖规则。

- 只要定义了 `DEEPSEEK_API_KEY`，服务就优先使用该变量。空值也会阻断文件回退。此时地址固定为 `https://api.deepseek.com`，模型由 `MARKET_SIGNAL_DEEPSEEK_MODEL` 选择，缺省为 `deepseek-flash`。若使用文件，`base_url` 填官方根地址，程序自行附加请求路径。
- 富途的 `FUTU_API_KEY` 和 `FUTU_SECRET` 必须成对提供。只设其中一个非空变量时，服务不会从文件补齐另一项。
- 本手册的启动包装器明确指定 `terminal_api`。改用长桥 HMAC 时需另行修改包装器的通道为 `sdk` 并安全注入 `LONGBRIDGE_APP_KEY`、`LONGBRIDGE_APP_SECRET`、`LONGBRIDGE_ACCESS_TOKEN`。当前包装器的私有 JSON 白名单不含这三项。不要在 Mac 执行 Windows 专用的 `longbridge-setup`，也不要假定 SDK 替代了所有 CLI 功能。

### 5.1　先隔离旧凭据，暂停自动简报

**现在由你将私带的 `agent.json` 和 `futu.json` 放进 `$APP/config/` 并执行 `chmod 600 config/agent.json config/futu.json`。** 改用私有环境变量时可跳过文件复制。不要复制旧的 `database.json` 或 DPAPI 密文。以下脚本只在 Mac 保存配置副本，暂停简报和推送。正式评级及其他任务在 API 启动后仍会运行。

```bash
cd "$APP"
export LB_BIN="$(command -v longbridge)"
export CODEX_BIN="$(command -v codex || true)"
.venv/bin/python -B - <<'PY'
import json, os, shutil
from pathlib import Path
backup = Path(os.environ["PRIVATE"])/"windows-config"
backup.mkdir(mode=0o700, exist_ok=False)
cfg = Path("config")
for name in ("analysis.json","market_context.json","sector_briefings.json"):
    p = cfg/name
    if p.is_file():
        shutil.copy2(p,backup/name)
for name in ("longbridge.local.json","feishu.local.json","longbridge.local.json.tmp","feishu.local.json.tmp"):
    p = cfg/name
    if p.is_file():
        shutil.move(str(p),str(backup/name))
cli = Path(os.environ["LB_BIN"])
if not cli.is_absolute() or not cli.is_file():
    raise SystemExit("请先安装长桥 CLI")
def update(name, **values):
    p = cfg/name
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    data.update(values)
    p.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n",encoding="utf8")
# 仓库默认使用 longbridge，服务在 PATH 中加入实际目录即可。
if json.loads((cfg/"market_context.json").read_bytes())["cli_executable"] != "longbridge":
    update("market_context.json", cli_executable="longbridge")
update("sector_briefings.json", enabled=False, auto_push=False, codex_review=False)
paths = [str(cli.parent)]
if os.environ.get("CODEX_BIN"):
    paths.append(str(Path(os.environ["CODEX_BIN"]).parent))
Path("work/executable-paths").write_text(":".join(paths),encoding="utf8")
PY
```

选择一种正式研判方式。保留 Codex 时，下列命令由操作者输入 Mac 上的目标会话 UUID，终端不回显。它只写入本机分析配置。不要把 Windows 的会话号当成已经接通的证明。

```bash
# 方案 A，保留 Codex 正式评级
.venv/bin/python -c 'import getpass,json,uuid,pathlib; t=str(uuid.UUID(getpass.getpass("Mac Codex session UUID: "))); pathlib.Path("config/analysis.json").write_text(json.dumps(dict(mode="codex",codex_thread=t))+"\n")'
```

```bash
# 方案 B，仅在决定采用独立 Web 时使用，跳过 A
printf '%s\n' '{"mode":"deepseek"}' > config/analysis.json
```

### 5.2　给后台准备私有环境

以下可选设置把缺少的凭据存入 Mac 用户私有目录。已有可用的 agent.json 与 futu.json 时相应字段直接留空。飞书从原机器人的管理端重新取得，不能从 Windows 加密文件直接迁用。已启用签名验证的机器人不能漏签名。需要自定义关键词时在 Mac 另建只含 `keyword` 字段的 `config/feishu.local.json`，与原机器人安全规则一致。

此方案的 `db-password`、`service-env.json` 和源配置文件是权限受限的**本机明文**。建议启用 FileVault，限制机器用户和备份访问。有既定密钥管理器时可改为在启动时注入同名环境变量。不要在聊天、命令参数、plist、日志或 Git 中写出密钥。下列脚本保留已有字段，留空不会删除值。多行 PEM 私钥请继续使用有效的 futu.json。交互输入只适合单行值。

```bash
cat > work/set-mac-secrets.py <<'PY'
import getpass, json, os, sys
from pathlib import Path
if not sys.stdin.isatty():
    raise SystemExit("Use the Mac terminal")
os.umask(0o077)
p = Path.home()/".config/market-signal/service-env.json"
env = json.loads(p.read_text()) if p.exists() else {}
for k in ("DEEPSEEK_API_KEY","MARKET_SIGNAL_DEEPSEEK_MODEL","FUTU_API_KEY","FUTU_SECRET","MARKET_SIGNAL_FEISHU_WEBHOOK","MARKET_SIGNAL_FEISHU_SECRET"):
    v = getpass.getpass(k+" (blank keeps current): ").strip()
    if v:
        env[k] = v
if bool(env.get("FUTU_API_KEY")) != bool(env.get("FUTU_SECRET")):
    raise SystemExit("Futu credentials must be supplied as a pair")
if env.get("MARKET_SIGNAL_FEISHU_SECRET") and not env.get("MARKET_SIGNAL_FEISHU_WEBHOOK"):
    raise SystemExit("Configure the webhook together with the signing secret")
tmp = p.with_suffix(".new")
with tmp.open("x",encoding="utf8") as f:
    json.dump(env,f)
tmp.chmod(0o600)
tmp.replace(p)
PY
.venv/bin/python work/set-mac-secrets.py
```

<a id="step-6"></a>

## 6　生成 Mac 统一入口，离线验收

创建下面的包装器，供终端和 launchd 共用。它不依赖交互 shell 的启动文件，固定本机数据库和行情通道。它不会打印密钥。部署在不同端口或库名时，需要先统一修改导入脚本、应用配置和包装器。当前项目 Codex 派发地址使用 8767，建议保持默认。

```bash
cd "$APP"
cat > work/run-mac.py <<'PY'
import json,os,shutil,sys
from pathlib import Path
os.umask(0o077)
root = Path(__file__).resolve().parents[1]
private = Path.home()/".config/market-signal"
os.chdir(root)
sys.path.insert(0,str(root))
extra = (root/"work/executable-paths").read_text().strip()
os.environ["PATH"] = ":".join([str(Path(sys.executable).parent),extra,str(Path.home()/".local/bin"),
    "/opt/homebrew/bin","/usr/local/bin","/usr/bin","/bin","/usr/sbin","/sbin"])
os.environ.pop("MARKET_SIGNAL_ANALYSIS_MODE",None)
os.environ.pop("MARKET_SIGNAL_EXTERNAL_JOB_WORKER",None)
secret = private/"db-password"
custom = private/"service-env.json"
for p in [secret,custom]:
    if p.exists() and (p.is_symlink() or p.stat().st_uid!=os.getuid() or p.stat().st_mode & 0o077):
        raise SystemExit("Insecure ownership or permissions on "+p.name)
if not secret.is_file() or not secret.read_text().strip():
    raise SystemExit("Missing database credentials")
os.environ.update(MARKET_SIGNAL_DB_NAME="quantmac",MARKET_SIGNAL_DB_HOST="127.0.0.1",
    MARKET_SIGNAL_DB_PORT="3306",MARKET_SIGNAL_DB_USER="msr_mac",
    MARKET_SIGNAL_DB_PASSWORD=secret.read_text().strip(),MARKET_SIGNAL_QUOTE_TRANSPORT="terminal_api",
    PYTHONUTF8="1",PYTHONUNBUFFERED="1",PYTHONDONTWRITEBYTECODE="1")
allowed = {"DEEPSEEK_API_KEY","MARKET_SIGNAL_DEEPSEEK_MODEL","FUTU_API_KEY","FUTU_SECRET",
           "MARKET_SIGNAL_FEISHU_WEBHOOK","MARKET_SIGNAL_FEISHU_SECRET"}
if custom.exists():
    values = json.loads(custom.read_text())
    if not isinstance(values,dict) or set(values)-allowed or not all(isinstance(x,str) for x in values.values()):
        raise SystemExit("Invalid private environment")
    os.environ.update(values)
cmd = sys.argv[1] if len(sys.argv)==2 else ""
if cmd in ("check","check-briefings"):
    from market_signal import analysis_control, research_entry, feishu_push
    r=research_entry.runtime()
    ctl=analysis_control.status()
    bot,bot_status=feishu_push.local_bot()
    print(dict(mode=r["provider"],model=ctl["model_version"],codex_cli=bool(shutil.which("codex")),
               bound=ctl["codex_bound"],longbridge=r["longbridge"]["transport"],
               futu=r["futu_configured"],deepseek=r["deepseek_configured"],bot=bot_status,
               signature=bool(bot.signing_secret.get_secret_value())))
    if not shutil.which("longbridge") or not r["futu_configured"] or r["account_access"]:
        raise SystemExit("Check local data configuration")
    if r["provider"]=="codex" and (not ctl["codex_bound"] or not shutil.which("codex")):
        raise SystemExit("Codex handoff not configured")
    if r["provider"]=="deepseek" and not r["deepseek_configured"]:
        raise SystemExit("DeepSeek not configured")
    if cmd=="check-briefings":
        plan=json.loads((private/"windows-config/sector_briefings.json").read_bytes())
        if plan["enabled"] and not r["deepseek_configured"]:
            raise SystemExit("Briefings require a separate DeepSeek configuration")
        if plan["enabled"] and plan["auto_push"] and bot_status!="ready":
            raise SystemExit("Configure Feishu before restoring automatic delivery")
    raise SystemExit(0)
commands = {"api":["-m","market_signal","serve","--port","8767"],
            "observe":["-m","market_signal","db","observe"],
            "schema":["-m","market_signal","db","validate-schema"],
            "status":["-m","market_signal","db","status"],
            "fingerprint":["dbcheck.py"]}
if cmd not in commands:
    raise SystemExit("Choose check, check-briefings, api, observe, schema, status or fingerprint")
os.execv(sys.executable,[sys.executable,"-B","-X","utf8",*commands[cmd]])
PY
chmod 600 work/run-mac.py work/executable-paths config/*.json
.venv/bin/python -B work/run-mac.py check
.venv/bin/python -B work/run-mac.py schema
.venv/bin/python -B work/run-mac.py fingerprint > work/destination.json
.venv/bin/python -B - <<'PY'
import json,os
from pathlib import Path
a=json.loads((Path(os.environ["BUNDLE"])/"source.json").read_bytes())
b=json.loads(Path("work/destination.json").read_bytes())
if a!=b:
    print("差异表", [k for k in a["tables"].keys() | b["tables"].keys() if a["tables"].get(k)!=b["tables"].get(k)])
    print("关键历史一致",a["pins"]==b["pins"])
    raise SystemExit("保持停机，排查差异")
print("指纹一致",len(a["tables"]),"张表",len(a["pins"]),"个关键历史记录")
PY
.venv/bin/python -B -m unittest discover -s tests
node --test tests/frontend.test.cjs
for archive in data/archives/resources/*.zip; do
  [ -f "$archive" ] || continue
  .venv/bin/python -B -m market_signal storage --verify "$archive"
done
```

源机 4.1 参考结果为两套 Windows Python 各 670 项测试通过，前端 87 项通过。Mac 应记录实际数字和任何平台差异。出现 `work.local_research_runtime` 导入错误，多半调用了仅供 Windows 的导出或验证入口。Mac 正常运行使用本节的包装器。低层配置检查只证明可加载，真实通道还要在第 8 节核验。

**上线前最后一道检查**　五份传输文件和库内指纹已通过，ZIP 核验通过，Mac 的数据库配置指向 quantmac，旧机仍停写，8767 未占用。正常启动会写入采集和队列记录，也可能按既有计划调用模型。只有准备好正式接管时再启动。仅测试历史恢复时到此为止。

<a id="step-7"></a>

## 7　登录后自动启动，先运行一套 API

使用 [Apple 用户级 LaunchAgent](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)。API 自带宏观采集、短线监测、价格复核、风险预测、板块调度和一个 worker 监督器。**不要再手动启动 `job-worker`**。下方命令只为指定角色生成一个 plist。用虚拟环境内的 Python 路径原样启动，不对它做 realpath，以免绕过 venv。

```bash
cd "$APP"
mkdir -p "$AGENTS" work/logs
cat > work/create-agent.py <<'PY'
import os,plistlib,sys
from pathlib import Path
root=Path(__file__).resolve().parents[1]
role=sys.argv[1]
if role not in ("api","observe"):
    raise SystemExit("unknown role")
label="local.market-signal."+role
p=Path.home()/"Library/LaunchAgents"/(label+".plist")
values=dict(Label=label,WorkingDirectory=str(root),RunAtLoad=True,KeepAlive=True,
    ThrottleInterval=30,ExitTimeOut=90,Umask=0o077,
    ProgramArguments=[sys.executable,"-B",str(root/"work/run-mac.py"),role],
    StandardOutPath=str(root/"work/logs"/(role+".out.log")),
    StandardErrorPath=str(root/"work/logs"/(role+".err.log")))
with p.open("xb") as f:
    plistlib.dump(values,f)
p.chmod(0o600)
print(p)
PY
.venv/bin/python -B work/create-agent.py api
plist="$AGENTS/local.market-signal.api.plist"
plutil -lint "$plist"
launchctl bootstrap "$DOMAIN" "$plist"
export BASE=http://127.0.0.1:8767
curl --noproxy 127.0.0.1 --retry 25 --retry-delay 2 --retry-connrefused -fsS "$BASE/health"
lsof -nP -iTCP:8767 -sTCP:LISTEN
launchctl print "$DOMAIN/local.market-signal.api" | grep -E 'state =|pid =|last exit'
```

应只监听 `127.0.0.1:8767`。允许 MySQL 和 worker 启动所需时间。若服务循环重启，先按第 9 节卸载本项目服务，再排查错误。不要一边用 launchd 一边手动再开一套。

**独立观察器是可选的。** 若切换时确认 Windows 正在独立运行 `db observe`，或确实要继续按 `config/observation.json` 的观察时点采集，再单独执行下列命令。它不替代后台研判 worker。

```bash
.venv/bin/python -B work/create-agent.py observe
obs="$AGENTS/local.market-signal.observe.plist"
plutil -lint "$obs"
launchctl bootstrap "$DOMAIN" "$obs"
launchctl print "$DOMAIN/local.market-signal.observe" | grep -E 'state =|pid =|last exit'
.venv/bin/python -B work/run-mac.py status
```

观察一次真实周期，核对 `work/observation_status.json` 的 `pid`、`updated_at` 和运行状态。旧机 PID 没有跨机意义。

**常开与访问。** 在 [Mac 睡眠设置](https://support.apple.com/guide/mac-help/set-sleep-and-wake-settings-mchle41a6ccd/mac) 中启用显示器关闭时防止自动睡眠，按机型设置来电恢复。用户级 LaunchAgent 要等该用户登录，锁屏和注销效果不同。启用 FileVault 后还应实测冷启动解锁。不要承诺无人登录就能恢复采集。确需从另一台电脑访问时，仅在已授权的 SSH 通道内转发本机端口。

```bash
# 在另一台已授权访问 Mac 的电脑执行，替换用户名和主机名
ssh -N -L 127.0.0.1:8767:127.0.0.1:8767 macuser@mac-mini.local
```

随后在访问端打开 [研究台](http://127.0.0.1:8767/market)。如果本地 8767 已占用，换一个本地转发端口时先核对项目的写入来源限制，优先保留 8767。不要把 API 或 MySQL 直接暴露在外网。

## 8　正式验收与恢复简报

### 8.1　核对真实服务

以下检查只读，行情部分只查 SPY。不要把整个运行日志或配置贴进聊天。

```bash
cd "$APP"
export BASE=http://127.0.0.1:8767
.venv/bin/python -B - <<'PY'
import json,time,urllib.request
read=urllib.request.build_opener(urllib.request.ProxyHandler({}))
def get(path):
    with read.open("http://127.0.0.1:8767/v1/"+path,timeout=45) as r:
        return json.load(r)
for _ in range(30):
    if get("analysis-jobs?limit=1")["worker_online"]:
        break
    time.sleep(2)
else:
    raise SystemExit("worker 未在线")
r=get("research/runtime")
if r["account_access"] or r["longbridge"]["broker_trade_enabled"] or r["longbridge"]["account_queries_enabled"]:
    raise SystemExit("只读边界不符")
print("worker online",r["provider"],r["longbridge"]["transport"],r["futu_configured"],r["deepseek_configured"])
o=get("research/validation/opportunities")
print("登记",o.get("registration_revision"),"验证",o["validation_revision"],"日期数",len(o["opportunities"]))
d=get("research/validation/diagnostics?revision="+str(o["validation_revision"]))
print(d["version"],d["rating_version"],d["through"],"风险样本",d["risk"]["model"]["observed"])
for ref in (13801,14493,15631):
    x=get("ratings?revision="+str(ref))
    print(ref,x["model_version"],x["published_at"],x["first_seen_at"],len(x["cards"]))
s=get("research/briefings")
print("简报",s["enabled"],"推送",s["auto_push"],"机器人配置",s["webhook"])
PY
.venv/bin/python -B -m market_signal research data-quotes --symbol SPY.US
.venv/bin/python -B -m market_signal research opportunities --revision 16911 --registration-revision 16728 --output work/pinned-opportunities.json
.venv/bin/python -B -m market_signal research diagnostics --revision 17558 --output work/pinned-review.json
```

下列编号是 2026-12-12 源机已有样例。实际迁移若在以后进行，不应拿今日数字覆盖未来真实结果。固定旧版本才适用这些参考数字。

| 类别 | 核对方法与通过条件 |
|---|---|
| 网页与服务 | 打开 [市场](http://127.0.0.1:8767/market)、[日历](http://127.0.0.1:8767/calendar)、[任务排期](http://127.0.0.1:8767/v1/research/rating-schedule) 和 [API 文档](http://127.0.0.1:8767/docs)。确认报价时段、日期、服务端实际模式。休市旧价不能当成实时报价。 |
| 行情与模型 | 检查长桥 SPY 的实际时间。富途核对同日标普现金指数、VIX 和跨资产所属日。长桥期权权限、SDK HMAC 真实授权仍须单列。配置就绪只表示配置可加载。 |
| 原评级与账本 | 查看 [13801](http://127.0.0.1:8767/market?revision=13801)、[14493](http://127.0.0.1:8767/market?revision=14493)、[14537](http://127.0.0.1:8767/stocks/NVDA.US?revision=14537) 和 [15631](http://127.0.0.1:8767/market?revision=15631)。核对 13807 模拟回执、15578 历史账页及最新账页。核对 [验证页](http://127.0.0.1:8767/history?mode=validation) 和 [全年汇总](http://127.0.0.1:8767/history?mode=annual&year=2026)。 |
| 联合研判 | 在 [研究复核](http://127.0.0.1:8767/history?mode=research) 预览 `change_review`，XLE.US 的 13801 与 14493 为同一窗口。再预览 `thesis_review`，AAPL.US 版本 15631 应可看到来源编号。预览合格不等于模型作答。 |
| 4.1 | [固定日历](http://127.0.0.1:8767/v1/research/validation/opportunities?revision=16911&registration_revision=16728) 有 120 个信号日。[固定复核](http://127.0.0.1:8767/v1/research/validation/diagnostics?revision=17558) 可回看 11 条文字反证和两次宏观转中性。更换正式模式后实时登记可能不同，先核对固定版本。 |
| 归档与连续性 | 旧 Windows 路径由应用兼容，不能批量改写库内路径。按下节实测下载及 SHA。重启后核对同一账页、回执、费用、评级与首次入库时间，无重复交付。 |
| 下一真实窗口 | 确认 Codex 领取或 DeepSeek 模型返回、真实入库、验证、模拟及归档。未到窗口写“待验”。历史中曾有新闻复评接管超时，原状态保留。新机应检查 `waiting_manual` 和过期原因，不能伪造领取或自动改模式。 |

### 8.2　核对旧归档实际可下载

```bash
.venv/bin/python -B - <<'PY'
from pathlib import Path
import hashlib,json,urllib.request
from market_signal.storage_archive import verify
base="http://127.0.0.1:8767/v1/research/storage"
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(base,timeout=60) as r:
    listing=json.load(r)
for meta in listing["archives"]:
    rid=int(meta["revision"])
    path=Path("work")/("mac-check-"+str(rid)+".zip")
    with opener.open(base+"/archives/"+str(rid),timeout=120) as src,path.open("wb") as dst:
        import shutil
        shutil.copyfileobj(src,dst)
    with path.open("rb") as f:
        if hashlib.file_digest(f,"sha256").hexdigest()!=meta["sha256"]:
            raise SystemExit("归档摘要不同")
    verify(path)
    print(rid,"ZIP 和内部引用通过")
PY
```

存储接口只列最近二十份归档，旧版 3461、3474 若仍保留但不在列表，可分别通过 `/v1/research/storage/archives/3461` 和 `/v1/research/storage/archives/3474` 抽验。上面的下载副本只有验证用途。所有原始 ZIP 均在第 6 节做本地校验。

### 8.3　按原授权恢复简报与飞书

先确认旧机保持停写、最近消息无待定投递、DeepSeek 可用且确认恢复原有费用与发送安排。没有恢复推送意图时保留暂停。**单独关闭 auto_push 并不能排除既有投递重试**，维持 `enabled=false` 可暂停简报循环。原配置在备份目录保留。

已配置机器人时，可用已有且仍有效的简报编号运行 `.venv/bin/python -m market_signal research preview-feishu --revision 编号`。此命令仅预览。若已过时，保留待验。预览不会证明真实投递成功。手动发送、补发、生成付费简报均需明确授权。

先运行 `.venv/bin/python -B work/run-mac.py check-briefings`。它会读取第 5.1 节备份的原计划，检查简报所需的 DeepSeek 配置及自动推送所需的飞书状态，只输出配置状态。要恢复全部功能，应看到 `futu=True`、`deepseek=True`、`bot='ready'`。若机器人要求签名，还应看到 `signature=True`。此检查不发送请求，不能证明密钥未过期或签名正确。

```bash
# 仅在确认要恢复原计划后执行。先按第 9 节停 API，核对无旧 worker 再操作
cd "$APP"
.venv/bin/python -B work/run-mac.py check-briefings
.venv/bin/python -B - <<'PY'
from pathlib import Path
import json,os
src=Path(os.environ["PRIVATE"])/"windows-config/sector_briefings.json"
cfg=json.loads(src.read_bytes())
print("恢复原计划",cfg["enabled"],cfg["auto_push"],cfg["provider"],cfg["scan_seconds"])
dst=Path("config/sector_briefings.json")
dst.write_bytes(src.read_bytes())
dst.chmod(0o600)
PY
.venv/bin/python -B work/run-mac.py check
```

重新按第 9 节启动 API。通过 [板块情报](http://127.0.0.1:8767/history?mode=briefings) 检查扫描时间、六个主题、下次自动任务与投递状态。原计划使用 120 秒扫描目标，盘前、盘中、尾盘、收盘和周末时段由服务维护。无需给这些任务额外配置 cron。农业资料通过原简报服务采集，需允许访问 NOAA CPC、USDM、USDA 和 ESMIS 的 HTTPS 公开页面。使用 [农业观测](http://127.0.0.1:8767/v1/research/agriculture) 核对五个基金、九家企业和各来源实际日期。真实时间按交易所日历、夏令时和提前收盘决定。

<a id="step-9"></a>

## 9　日常维护、故障与回退

### 停止与重启

先查活动任务，避开正在交付、写账、推送或模型接管的时间。以下命令在已登录的图形用户终端执行。只操作本项目的标签。独立观察器仅在确实安装了该角色时操作。

```bash
export APP="$HOME/Services/market_signal"
cd "$APP"
export DOMAIN="gui/$(id -u)"
export AGENTS="$HOME/Library/LaunchAgents"
export PRIVATE="$HOME/.config/market-signal"
export BASE=http://127.0.0.1:8767
# 停 API
launchctl bootout "$DOMAIN" "$AGENTS/local.market-signal.api.plist"
# 停全套时，若另装了观察器，单独执行
if launchctl print "$DOMAIN/local.market-signal.observe" >/dev/null 2>&1; then
  launchctl bootout "$DOMAIN" "$AGENTS/local.market-signal.observe.plist"
fi
lsof -nP -iTCP:8767 -sTCP:LISTEN || true
pgrep -f 'market_signal (serve|job-worker|db observe)' || true
```

等待旧进程退出，确认 8767 释放。变更配置、备份或回退时，先完成相应操作再启动。重新启动已有 plist 不需要重新生成文件。

```bash
launchctl bootstrap "$DOMAIN" "$AGENTS/local.market-signal.api.plist"
curl --noproxy 127.0.0.1 --retry 25 --retry-delay 2 --retry-connrefused -fsS "$BASE/health"
# 若此前也运行独立观察器，且本次需要恢复，再运行下一行
# launchctl bootstrap "$DOMAIN" "$AGENTS/local.market-signal.observe.plist"
```

日志在 `work/logs/api.out.log`、`work/logs/api.err.log`、`work/job-worker.log` 和可选的 `work/logs/observe.*.log`。仅在本机查看并脱敏，给日志设置轮转。定期检查 `df -h`、MySQL 占用、归档空间和备份恢复能力。更新 Homebrew Python 后若 venv 不可用，停服务后用锁定依赖重建同一路径并重新测试。更新 CLI 后复查 `work/executable-paths` 与 `cli_executable`。

| 现象 | 处理 |
|---|---|
| Windows API 停了又起来 | 检查计划任务、暂停标记和守护进程。确认停写后重做最终导出。 |
| 缺少 quant.sql 或 source.json | 回旧机按第 3 节导出。只有代码的环境可以做单元测试，不能恢复历史。 |
| MySQL 报已有库、1045、1819 或包过大 | 分别核对空目标、TCP 登录路径与用户授权、密码复杂度和 max_allowed_packet。不要覆盖非空库。 |
| 指纹不同 | 确认比的是同一最终包、导入完整、两端均未启动写入。按表区分行数、摘要、自增位置与排序规则，检查客户端版本、字符集和时区。禁止手改 SHA 或时间戳。 |
| `worker_online=false` | 先看 MySQL 服务、项目库授权、日志和是否另有旧 worker 占用协调锁。验证从包装器启动，不能只看网页可打开。 |
| 行情阻断或登录后仍无报价 | 核对当前 macOS 用户、授权、绝对可执行路径、serve 命令和 API 权限。旧 DPAPI 不可用于 Mac。部分缺权仅标记对应数据。 |
| Codex 等待或过期 | 检查同一用户下的 CLI、会话 UUID、运行中的本地服务与是否收到接管请求。超过 15 分钟按原协议处理。需要更换模式时单独决策并重启。 |
| 飞书 invalid 或重复风险 | 先停简报，确认 Mac 凭据、关键词、签名、历史投递回执及 Windows 已停。不要连续点击推送。 |
| 重启后服务未恢复 | 确认专用用户已经登录、MySQL 正常、plist 的路径和权限正确。移动项目后需先卸载旧标签，再用新绝对路径生成 plist。 |

### 回退分界

**Mac 尚未启动写入。** 保持 Mac 服务关闭，保留导入现场。若已生成 plist，先按下方方式移出 LaunchAgents，防止下次登录自动启动。确认 Windows 仍是唯一最新数据源，再恢复其原启动入口。

**Mac 已启动过生产 API、独立观察器或其他写入进程。** 按已经新增数据处理。先停 Mac 全部项目写入，保留 Mac 数据库和磁盘归档，Windows 继续停写。两端都写过时保留双方副本，先对比首次入库和修订，不直接合并。切勿用旧副本覆盖新记录。

```bash
# 仅供回退，必须先执行本节的停止步骤
cd "$APP"
RETURN="$HOME/market-signal-return-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -m 700 "$RETURN"
for role in api observe; do
  f="$AGENTS/local.market-signal.$role.plist"
  if [ -f "$f" ]; then mv "$f" "$RETURN/"; fi
done
# 若有 Mac 新写入，保留包含全库和新增归档的回退包
.venv/bin/python -B work/run-mac.py fingerprint > "$RETURN/source.json"
mysqldump --login-path=ms_admin --protocol=TCP -h127.0.0.1 -P3306 \
  --single-transaction --quick --no-tablespaces --set-gtid-purged=OFF \
  --default-character-set=utf8mb4 --hex-blob --skip-add-drop-table --no-autocommit \
  --result-file="$RETURN/quant.sql" quantmac
tar -czf "$RETURN/data.tar.gz" data
.venv/bin/python -B work/run-mac.py fingerprint > "$RETURN/end.json"
cmp "$RETURN/source.json" "$RETURN/end.json"
(cd "$RETURN" && shasum -a 256 quant.sql data.tar.gz source.json > SHA256SUMS)
```

回退包与 Mac 最新源码、业务配置和私有凭据分开保管。通过加密通道传回 Windows。在**独立目录和新空库**恢复 SQL 与 data，保留 Windows 的 CLI、原用户 DPAPI 和工作环境。若从 8.4 回 8.0，先看 [MySQL 官方降级限制](https://dev.mysql.com/doc/refman/8.4/en/downgrading.html)，存在不兼容特性时使用同系列独立实例。以下为新空库名 `quant_return` 的示例，须使用有权限的本地管理员、确认库名未使用。先在 Windows 核对回传摘要，解出 data 到独立项目，再在这个项目目录的 cmd 中执行。

```bat
mysql --login-path=ms_admin --protocol=TCP -h127.0.0.1 -P3306 -e "CREATE DATABASE quant_return CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;"
```

只有以上建库成功才继续。Windows 的 `ms_admin` 是本机单独建立的管理员登录路径，与 Mac 的同名路径无共享关系。按现场更新回退包目录。可用第 3 节的 mysql_config_editor 命令建立 Windows 管理员的 ms_admin 登录路径。

```bat
set "RETURN=E:\quant\market-signal-return-实际时间"
mysql --login-path=ms_admin --protocol=TCP -h127.0.0.1 -P3306 --default-character-set=utf8mb4 quant_return < "%RETURN%\quant.sql"
```

导入成功后，给 Windows 项目服务用户授予新库所需权限，更新独立目录中的 `config/database.json` 指向 `quant_return`。下面只核对新库，不启动采集。

```bat
set "MARKET_SIGNAL_DB_NAME=quant_return"
"D:\miniforge3\envs\quant\python.exe" -B -X utf8 -c "from work.local_research_runtime import configure; configure(); import dbcheck,os; from pathlib import Path; print(len(dbcheck.verify_restore(Path(os.environ['RETURN']))['tables']))"
```

只有核对成功后才启用指向新目录和新库的 Windows 启动入口。若旧任务仍指向旧目录，必须先改对。仅当回退到原 Windows 数据且原计划任务仍正确，才在原目录移除**本次创建的** `work\pause-service-recovery`，并执行以下恢复命令。切换前原本禁用的任务仍应保持禁用。

```bat
schtasks /change /tn "MarketSignal-LocalCollector" /enable
schtasks /run /tn "MarketSignal-LocalCollector"
```

## 10　交付验收表

| 核对项 | 现场记录 |
|---|---|
| 最终包 UTC 时间、清单 SHA-256 一致 | □ |
| Mac 架构、macOS、Python、Node、MySQL、长桥与 Codex 版本 | □ |
| Windows 项目进程停写，计划任务已记录，回退副本保留 | □ |
| 源库与目标库表数、各表内容与下一自增值、历史时间一致 | □ |
| 磁盘归档及历史 ZIP 下载与内部摘要一致 | □ |
| 仅 127.0.0.1:8767 监听，worker 在线，观察器是否启用已记录 | □ |
| 模型模式、原评级、模拟回执、验证原报告和行业登记匹配 | □ |
| 只读行情与宏观数据源可用，权限缺口单独标记 | □ |
| 简报、飞书、预约已按原授权恢复或明确保持暂停 | □ |
| 用户登录自启、锁屏采集、重启去重和断电恢复实测 | □ |
| 下一次正式收盘、模型接管、账页、验证、简报投递 | □ 待真实窗口 |

**验收范围。** 旧项目曾在 Windows MySQL 8.0.45 的隔离库演练完整导出、恢复与拒绝二次导入。那次 19 张表、59 份评级、498 张卡片和两份 ZIP 是当时样本，旧记录在 Windows 的 `work/mac-db-rehearsal/verified.json`。当前 4.1 参考结果见 [本次系统核对](../data/runs/2026-12-12/research-41/verification.json)。本手册更新时没有停止 Windows 或生成最终包，也没有连接目标 Mac。Mac 上的软件安装、实际数据库导入、钥匙与会话授权、launchd 启停和下一个真实市场窗口必须按现场情况填写。
