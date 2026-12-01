# 运行与验收手册（本地采集与网站聊天）

Memory 运行记录更新至 2026-12-01。开发环境运行持久聊天与会话摘要，专用测试环境已验证跨会话自动写入。采集操作与验收记录沿用原范围。命令在项目根目录的 PowerShell 执行。下文 `cs` 是 CLI 简写，可在当前终端定义：

```powershell
function cs { & .\.venv\Scripts\python.exe -B -m chainscope @args }
```

## 网站主 LLM 聊天（本地开发）

这是已完成联调的开发入口，和下文的本地采集 Agent 分开。前置条件：项目自身 `.venv` 与 `frontend` 依赖已就绪，虚拟机 PostgreSQL 账户库可连接并已有对应结构，现有 `.env`/环境中已配置 `WEBAPP_*`、`AUTH_*` 和研究模型凭证。网页聊天不执行 MySQL 研究工具；登录成功不代表数据集授权已接通。秘密仅由现有配置读取，不放入命令或文档。

在项目根目录的一个 PowerShell 终端启动后端：

```powershell
.\.venv\Scripts\python.exe -B python/tools/run_webapp.py
```

另开一个以项目根目录为当前位置的终端启动前端：

```powershell
Set-Location frontend
npm run dev
```

后端监听 `127.0.0.1:8000`，前端固定 `localhost:5173`，Vite 将 `/api` 转发到后端；端口已占用时应先核对已有服务，不重复启动。浏览器使用 [工作台](http://localhost:5173/)或 [AI 对话](http://localhost:5173/research/new)，通过已有账户登录；不要换成 `127.0.0.1:5173`，默认来源检查使用 `http://localhost:5173`。使用项目根目录的 `.venv`，不要误用父目录中的环境。

聊天支持真实流式回复、当前页追问、停止、打断和手动重试。Enter 发送，Shift+Enter 换行，中文输入法确认候选词不发送。消息独立滚动，输入框常驻；向上阅读时不自动拉回，窗口变化时维护原跟随意图。刷新、离页、新建对话或切换账户会清空当前页对话，不提供历史恢复。

| 配置 | 对应已实现职责 |
| --- | --- |
| `config/research_models.yaml`、`config/research_runtime.yaml` | 主备模型、生成参数和单轮预算 |
| `config/research_prompts.yaml`、`prompts/` | 提示词登记和独立 TXT 正文；决策模板版本为 2 |
| `config/web_chat.yaml` | 网页聊天实例/用户并发、历史条数、心跳、写出超时和发布事件前的登录复核间隔 |
| `config/research_tools.yaml` | 已实现只读数据工具的执行策略，尚未用于网页研究调度 |

模型配置允许指定环境变量覆盖，修改 YAML/TXT 后需重新装配/重启对应服务，不是热更新。后端启动不自动迁移或建表；开发注册/重置验证码输出到后端终端，不能当成生产邮件。生产账户库装配与公网部署未完成，不将 Vite 开发服务对公网发布。三个专业 subagent、网站数据授权与工具执行、报告和持久任务的边界见 [数据分析方案第 27～29 节](data-analysis-agent-design.md)。

最近验收记录（2026-11-15）：真实浏览器登录、流式回复、追问、停止、重试及布局验证通过；前端 150 项通过，Lint、类型检查、构建通过；Python 475 项通过、221 项跳过，另有 5 个子测试通过。长消息布局使用明确标记的合成 SSE，窗口尺寸验证不代替真实手机软键盘或生产容量验收。本次文档更新不重新运行上述验收。

## Memory 基础服务（2026-11-16 环境准备）

已在 Ubuntu 虚拟机部署 Qdrant 1.20.1，官方镜像内容摘要固定在 `deploy/memory/qdrant/compose.yaml`。服务仅发布 Linux 回环地址 6333，采用独立 CA、HTTPS 和读写分离 API Key，数据目录为 `/home/hadoop/chainscope-services/qdrant/storage`，快照目录为同级 `snapshots`。容器以 UID 1000 运行，限制为 2 vCPU、2 GiB；使用日志轮转和 `unless-stopped` 重启策略。

Windows 私有运行材料保存在 `%LOCALAPPDATA%/ChainScope/memory`，已限制目录 ACL。仓库不保存 CA 私钥、服务器私钥、真实 API Key 或数据目录。`connections.json` 保存开发机读取连接所需的私有参数；CA 私钥留在 Windows，未分发给容器。

`python/tools/memory/run_memory_tunnel.py` 的私有运行副本由用户登录启动项通过项目 `pythonw.exe` 无窗口启动：Windows `127.0.0.1:6333` 转发到 Linux Qdrant；Linux `127.0.0.1:17890` 转发到 Windows 既有 `127.0.0.1:7890` 下载代理。转发进程使用已验证的 SSH 身份文件，独占运行、自动重连，日志有容量上限。Docker 的独立 systemd drop-in 使用该回环代理；没有把 Windows 代理开放到 LAN。

初次准备与部署入口如下，第二条在 Linux 终端执行。安装脚本需要 sudo，会应用 Docker 代理并在配置改变时重启 Docker，核对原有运行容器恢复情况，然后部署 Qdrant。PostgreSQL 保持 18.6，启动策略已调整为 auto；脚本不更新 PostgreSQL 软件包。

```powershell
.\.venv\Scripts\python.exe -B python/tools/memory/prepare_memory_environment.py
```

```bash
sudo bash /home/hadoop/chainscope-services/qdrant/install-linux.sh
```

检索基础设施验收只使用随机命名的独立测试集合，结构检查使用合成向量，不代表真实语义模型效果：

```powershell
.\.venv\Scripts\python.exe -B python/tools/memory/check_memory_services.py prepare
```

```bash
sudo docker restart chainscope-memory-qdrant
```

```powershell
.\.venv\Scripts\python.exe -B python/tools/memory/check_memory_services.py finish
```

本次通过：TLS 与匿名拒绝、只读 Key 写入拒绝、BM25 关键词检索、合成向量检索、RRF 融合、实体匹配、用户及状态过滤、容器重启后的点与索引读取。独立验收集合已清理；开发和测试集合为空，分别为 `chainscope_memory_dev_v1` 和 `chainscope_memory_test_v1`。转发子进程中断后的自动重连也已验证。

PostgreSQL 的 development/test 已显式准备 `research` 和 `research_checkpoint` schema；checkpoint 由固定依赖版本的官方初始化器管理，运行账号不具备 DDL 权限。两套库的 checkpoint 写入、连接重建后读取及测试 thread 清理均通过。现有 Redis 两个实例通过证书校验、healthcheck 账号认证和 PING 检查。这些环境证据不代表网站已自动保存聊天或记忆。

向量服务复用项目原有 `DASHSCOPE_API_KEY`，未安装 Ollama 或本地模型。`config/memory/services.yaml` 使用 `text-embedding-v4`、1024 维。本次发现原变量值前混入额外字符，验证原值中有效 Key 后仅清理多余前缀，未切换到另一把 Key；对应的北京业务空间 `DASHSCOPE_BASE_URL` 已保存到本地 `.env`。真实接口返回的维度与数值检查通过，并通过独立问题的真实向量召回、关键词检索及 RRF 融合验收，测试集合已清理。

```powershell
# 填写真实百炼 API Host 后执行；只在验证成功后保存非秘密 Base URL。
.\.venv\Scripts\python.exe -B python/tools/memory/check_memory_embedding.py --base-url 'https://<业务空间ID>.cn-beijing.maas.aliyuncs.com/compatible-mode/v1' --save-endpoint --verify-qdrant
```

Qdrant SDK 1.20 的自动版本探测没有继承自定义 CA，曾产生探测警告；验收工具改为先用相同 CA 和认证显式核对固定版本，再关闭重复探测。实际服务版本 1.20.1 与固定镜像匹配。PostgreSQL 备份恢复和 Qdrant 快照恢复仍需后续演练；当前未实施生产高可用。业务记忆与网站持久化接线按后续实现步骤推进。

2026-11-16 提交前补齐中文注释，明确各工具的输入输出、写入副作用、权限、事务边界、资源回收及失败清理。静态检查通过；全项目 Python 默认测试 475 项通过、221 项跳过，另有 5 个子测试通过；前端 150 项、Lint 和构建通过；研究包 Mypy 42 个源文件通过。前端标题用例改为等待 effect 的可观察结果，消除读取旧标题的时序问题；本轮注释修改未重新安装服务或调用云端模型。

2026-11-17 将 Memory 工具、配置与部署模板分别归入各自的 `memory/` 目录，并建立研究包的 `memory/` 业务模块。仓库命令已同步；Linux 服务目录、Windows 私有材料及启动项使用的脚本副本继续沿用原路径。本次仅调整源码归类，没有执行环境准备、数据库初始化或真实模型调用。

2026-11-17 第三步实施会话存储与独立 `mem0001` 迁移：开发和测试库已有会话、轮次、消息、摘要四表，迁移完成时业务行均为空。后续第四步已接入网页持久化：首次发送后 URL 为 `/chat/:conversationId`，可刷新恢复、选择历史、停止与删除。迁移命令与账户外键前提见 [版本化迁移](database-migrations.md#memory-会话业务迁移)。

持久化参数维护在 `config/memory/runtime.yaml`，每项附中文单位与用途。修改后重启后端，正在运行的配置快照不会热更新；凭证仍只在 `.env`。共享 SSE/实例限流继续维护在 `config/web_chat.yaml`，模型参数维护在研究配置，三处不重复定义同一个参数。

浏览器通过 Memory API 读取历史，旧 `/api/chat/turn` 保留兼容协议。第五步引入了会话摘要。预算不足时有界等待摘要，未就绪则保留问题供重试。单条问题超限时提示拆分。关闭页面停止生成，已提交正文可恢复，无心跳轮次按 YAML 水位在下一次访问时收尾。

2026-11-20 Memory 使用 `mem0002`。摘要参数、租约、重试、连接池在 `config/memory/runtime.yaml`，摘要模型及提示词登记分别在 `models.yaml`、`prompts.yaml`；修改后重启后端和 Worker。Windows 后端须用 `python/tools/run_webapp.py` 的兼容事件循环启动。

Linux Worker 在 `/home/hadoop/chainscope-services/worker/project`，使用 Python 3.12.16 和锁定依赖。只导入开发 PG 运行账号、模型 Key、本机 coordination_app 身份，不导入迁移密码或网站 AUTH Key。PG 为已验证 TLS 的 `127.0.0.1:5432`；协调 Redis 为 TLS `127.0.0.1:6380/0`，使用 `cs:dev:coord:memory:development:` 前缀，与缓存实例 6379 分开。Linux 开发模型访问复用 SSH 回环代理 17890，Windows 转发和代理须可用。

用户级 systemd 服务 `chainscope-memory-worker`、`chainscope-memory-beat` 已启用，管理员已启用 hadoop 的 linger。进程异常退出会重启；模型任务仍遵守 PG 有限重试和预算，不随进程重启清零。Linux 终端查询：

```bash
export XDG_RUNTIME_DIR=/run/user/$(id -u)
systemctl --user status chainscope-memory-worker chainscope-memory-beat
journalctl --user -u chainscope-memory-worker -u chainscope-memory-beat -n 50
cd /home/hadoop/chainscope-services/worker/project
.venv/bin/python python/tools/memory/run_memory_worker.py status
```

failed 作业排查原因后，可显式执行 `run_memory_worker.py retry --id '实际作业 UUID'`；提示词/模型/分块策略改变时加 `--restart-checkpoint`，只丢弃该失败摘要的执行快照，不删除原文或有效摘要。清理任务修复使用 `--kind cleanup`。重排追加有限预算并保留历史计数，不自动无限重试。

`prepare_memory_worker.py` 在既有私有目录生成源码包及最小运行 JSON；源码包不含 .env，JSON 含秘密，传输后由 `configure-linux.sh` 写入模式 600 的 Linux .env 并删除 JSON。`install-linux-user.sh` 安装用户服务；无人登录开机启动需管理员执行 `sudo loginctl enable-linger hadoop`。本步验证进程重启和 linger 配置，没有重启整台 Linux。

针对性验证命令如下，仅操作测试库中随机创建的测试账号；夹具不自动执行迁移，先确保测试账户迁移与 Memory 迁移均在 head。测试结束按随机 UUID 清理数据，不删除 schema 或已有账号。

```powershell
$env:CHAINSCOPE_TEST_POSTGRES = '1'
.\.venv\Scripts\python.exe -m pytest -q python/tests/research/memory
```

### 长期记忆自动写入的测试验收（2026-11-30）

测试 PostgreSQL 为 `chainscope_app_test`，Memory 版本为 `mem0004`。开发库 `chainscope_app` 仍为 `mem0002`，开发 Worker 和 Beat 继续运行原版本。网站和 Worker 各自加载 `config/memory/runtime.yaml` 的 `extraction.enabled`，默认值为 `false`。开关启用后只处理新完成轮次。Linux 提取 Worker 需要锁定版本的 Qdrant 客户端、有效的 `services.yaml` 私有连接文件路径、DashScope 配置和模型网络。第五步的最小部署包仅带摘要运行材料。

真实模型实验用三个独立合成会话验证了新增 7 天偏好、同义复述跳过、明确更正为 30 天。真实检索回读同一记忆的第二版。另一次实验通过测试网站 HTTPS 接口提交 21 天偏好，观察到 SSE 完成、隔离的 Linux Beat 自动扫描、Worker 领取、Outbox 同步及来源引文回查。测试结束后已移除实验集合、队列及账号。日常集合不会留下这些样例。

诊断时按同一用户和轮次查询 `research.memory_jobs`，再按记忆 ID 和版本查看 `research.memory_versions`、`research.memory_sources` 和 `research.memory_index_outbox`。作业成功并返回 NOOP 时无需新增索引事件。Beat 的测试 profile 默认使用独立的 `celerybeat-schedule-test`，临时实例可通过 `--schedule` 显式指定自己的状态文件。

### 第九步的网页长期记忆验收（2026-12-01）

`config/memory/runtime.yaml` 的 `turn_memory.enabled` 控制回答前检索及设置页管理，可与 `extraction.enabled` 分别启用。网页管理和索引需要 mem0003 或 mem0004，自动提取需要 mem0004。更正或删除需要对应环境的 Worker 消费索引事件。开发库仍是 mem0002；日常配置的两个开关均关闭。

在专用测试库使用随机账号、回环 HTTPS、独立 Chromium、真实模型和隔离 Qdrant 集合完成四次新会话。保存 7 天偏好，跨会话读回，网页更正到 14 天，再次跨会话读回，随后删除。更正后索引同步前旧版被 PG 拦截；删除后在索引同步前重新提问，决策与正文均未收到旧偏好。索引最终保留 deleted_by_user 墓碑。测试调用真实 Worker 执行入口，仅处理本例编号；不消费常驻队列。账号和集合由测试夹具清理。

如需复验，先在 frontend 运行 `npm run build`。在有可用 Chromium、Playwright、测试 PG、Qdrant 和模型连接的环境中，显式设置 `CHAINSCOPE_TEST_POSTGRES=1` 和 `CHAINSCOPE_TEST_MEMORY_BROWSER=1`，从项目根目录执行 `python -m pytest -q python/tests/research/memory/test_research_memory_browser.py`。可用 `CHAINSCOPE_PLAYWRIGHT` 指向已安装模块、`CHAINSCOPE_CHROMIUM` 指向浏览器可执行文件；该实验会消耗实际模型请求。

## 本地采集 Agent

```powershell
.\.venv\Scripts\python.exe -B python/tools/chat_collection.py
```

在 PyCharm 也可使用 `ChainScope Agent` 运行配置。配置或代码改变后重新运行聊天入口以加载新版本。

例如输入“把 bem 从已有进度继续采集到 2026-10-19 19:40（北京时间），并入库”。服务列表与既定预算内的明确要求直接执行，不要求复制编号。仅写时分默认当天北京时间、缺秒按 00；明确时刻不会被替换成启动时最新高度。只写“到现在”则固定准备计划时的最终确认高度。

查询或“先看计划”不启动采集；预览后可回复“确认”。输入 `你 >` 只表示仍可提问，后台结束通知不需要新输入触发，也不定时请求 LLM。

默认预算为 21600 秒（360 分钟）、2000 次采集进程 HTTP 尝试，是安全断点处检查的软上限，包含采集重试，不包含模型调用和计划准备查询。结束、暂停或失败保存事件并触发报告；四项进度达到目标才报告完成。当前来源与预算以服务列表实际配置为准。

`/exit` 退出聊天而不停止后台采集，重开补报未处理事件；“停止 bem 采集”请求安全停止。恢复原运行沿用原目标和剩余预算。额外预算及异常恢复使用 `/budget`、`/recover` 本地管理入口，不由模型自行增加额度或修改数据库。历史可通过自然语言查询，运行、事件身份和时间语义见 [数据说明](data.md)。

以下为已有 CLI 操作。日常 Agent 采集不需要逐项执行这些维护命令；修复、重做、迁移和定时注册仍是单独操作。

## 1. 首次准备

```powershell
cs init-db                      # 新环境或显式升级时执行，当前最新迁移为 0009
cs check                        # 包括与 models.py 的完整结构比对，schema_differences 应为空
cs job-create --job bem --token 0x5ce033b2bfca3af30b3e8c8457deaf776a8b695a
```

上面的建库/建任务命令用于首次准备，已有 BEM 任务从保存进度续采，不重新创建。`job-create` 会用 eth_getCode 查找部署区块并读取 decimals。也可以按北京时间指定范围，结果显示换算出的区块和区块时间：

```powershell
cs job-create --job bem --token 0x5ce033b2bfca3af30b3e8c8457deaf776a8b695a --from 2026-10-01T08:00 --to 2026-10-08
```

- 时间不带时区按北京时间；只接受整秒，带小数秒会报错（区块时间戳只精确到秒，同一秒可能有多个区块，这些区块总是一起算进或一起排除）。
- 范围是 [from, to)：包含开始时刻，不包含结束时刻。`--to` 不能晚于现在；省略 `--to` 表示一直跟随最新确认区块。
- 开始时间早于部署时自动改为部署区块；晚于部署时会提示之前的事件不采集、持仓不完整。
- 任务只保存区块号。再次运行 `job-create` 同名任务会被拒绝；继续采集用 `sync`，它从已保存的进度接着做。

```powershell
cs pools discover --job bem     # 扫描 PancakeSwap V2/V3 工厂事件，找出 BEM 的所有池子
cs pools list --job bem         # 报价币是 WBNB/USDT/BUSD/USDC 的池子自动启用，其余默认停用
cs pools enable --job bem --pool 0x...   # 人工确认后启用；会从池子创建区块起重做窗口
cs labels-import                # 导入 config/address_labels.toml
```

最好在第一次 `sync` 之前执行 `pools discover`，这样回填只做一遍。拆分进度后，启用新池子只重做相关 Swap 窗口，保留正式 Transfer 和它的连续进度。旧 SQD 主采任务仍沿用原来的合并窗口规则。

BEM 池子处理记录：

| 日期 | 池子 | 配对代币 | 决定与依据 |
| --- | --- | --- | --- |
| 2026-10-23 | `0x818b63ea136f9b9a0e72e20fb382e2e2b9e370d9`（PancakeSwap V3，1%） | TapeRobot | **已启用**。截至区块 129131520 有 2139 笔 BEM 进出、持有约 801 BEM。启用时重置 5 个 Swap 窗口（从 128897797 起），Swap 进度回到 128897796，正式 Transfer 不变；下一次采集补回。成交另一侧是 TapeRobot，没有美元价格 |
| 2026-10-23 | `0xe13678e66f366890f16519df71985ec24921253c`（PancakeSwap V2） | TAPEFLAP | 保持停用：截至区块 129131520 没有 BEM 进出（空池） |
| 2026-10-23 | `0xed3da4a18eaf8e82ae5ba4ab3896e5a1ab1a6805`（PancakeSwap V2） | 结晶行动 | 保持停用：截至区块 129131520 没有 BEM 进出（空池） |

三个池子已写入 `config/address_labels.toml`，均为未核实标签。配对代币是否为项目官方代币未经核实；停用的池子以后有交易时，下次 `pools discover` 后重新评估。

`pools discover` 默认从部署区块扫到最终确认高度，按段进行（`--chunk-blocks`，默认 100 万个区块，约 9 天）。每段完成就保存找到的池子，并在终端打印进度。中途失败时，报错会给出 `--from-block`，从那里继续即可。也可以先用 `--to-block` 只扫部署后的前几段。

## 2. 日常运行

2026-10-16 起，`sync` 默认采用 **Alchemy 每窗完成后正式提交转账，SQD 独立补充池子与 Swap**（不再全量重读、比对转账）。本次命令开始时固定最终确认截止区块，完成后停止；不自动追随后来新增的区块，也不自动注册定时任务。

```powershell
cs sync --job bem                              # 边采边提交正式转账，再独立补充买卖
cs sync --job bem --phase collect              # 只保存待核验转账，不进入正式统计
cs sync --job bem --phase supplement           # 提交已有完整暂存窗口，再继续补买卖
cs sync --job bem --until-block 127813580       # 继续本轮原先固定的截止范围
```

一次手动启动并在采齐后自动做库内核验、持仓链上核对和基础分析，可运行：

```powershell
.\.venv\Scripts\python.exe -B python/tools/run_bem_history.py --trace-memory
```

该入口仅运行本次固定截止范围，不注册定时任务。运行报告写在 `reports/bem-hybrid-full-*.json`；同名 `.stop` 文件用于安全停止，程序在页、窗口或发现分段的事务边界退出。发现数据冲突会停止等待人工处理。报告只有在覆盖完整、库内核验及持仓核对通过时才写 `status: completed`；测试通过或主采结束都不能替代全量完成证据。

- 迁移 0008 在 0007 基础上只新增 `block_headers`、`supplement_jobs`、`swap_windows`，保留全部旧表的数据、页游标和连续进度。
- Alchemy 每页最多 1000 条；页面与 pageKey 在同一事务提交。游标超过 8 分钟时，仅重读该窗口；旧代数据保留为证据，当前代单独计数。窗口过密则拆分，不从头重采整个历史。
- `pending_transfers` 不链接正式 `window_events`，不参与 `query`、持仓缓存和正式排行。默认完整 Alchemy 窗口通过本地字段/分页、原有回执抽查、事务读回检查即可推进 `verified_through`，标记 `local_checked`；没有声称全量双源核验。SQD 只补轻量区块元信息，不请求转账明细字段；缺失元信息可由主 RPC 补齐并缓存。
- `status` 的 `collected_through` 是连续已采集位置，`verified_through`（别名 `transfers_committed_through`）是本地检查通过的连续正式转账位置；`pending_events_saved` 包含完整/尚在分页的当前代待核验事件。`awaiting_verification_events` 只统计已采完窗口中等待核验的事件。两种进度不能混用。
- SQD 按 5 万区块发现已配置 PancakeSwap V2/V3 工厂的池子，先提交池子及相关 Swap 进度回退，再保存发现进度。中断后重复尚未记账的一段是安全的；不会跳过未提交范围。每段完成后补充已覆盖的 Swap 窗口，使用本地正式 Transfer 判断交易归属；不会重新下载整份 Transfer，也不会回退转账进度。
- Alchemy 的额度/重试耗尽型故障会切换到 SQD，仅保存待核验数据。SQD 来源数据必须等 Alchemy 恢复后才能独立核验；SQD 不能验证自己。错误参数、数据冲突不会伪装成额度耗尽。
- SQD 补充失败不撤销已提交的 Alchemy 转账。`swaps_verified_through` 单独记录买卖覆盖，查询明确标注 none/partial/complete。退出码 2 表示至少一类覆盖尚未完整，不能当作全流程采齐。隔离返回 3，其他失败返回 1。不自动付费或升级。
- 老的 `--primary sqd` 只用于尚未拆分进度的旧任务；已拆分任务拒绝切回旧窗口路径。`--no-reconcile` 不用于绕过本地入库检查。

```powershell
cs sync --job bem --max-minutes 30 --trace-memory   # 回填；可以随时 Ctrl+C，下次自动续采
cs status --job bem --max-lag-blocks 2000          # 先读当前最终确认高度；落后超过时退出码 2，读不到时退出码 4
cs query --job bem --from 2026-10-01 --to 2026-10-08
```

- `sync` 默认保留本地数量、金额合计、指纹读回，并抽查每窗最多 3 笔 Transfer 和 3 笔 Swap 回执；不做全量 SQD/Alchemy 转账比较。数据不一致的窗口被隔离：差异写入 `window_diffs`，窗口标为失败且不自动重试，水位不会越过它，相应的转账/买卖连续进度独立；命令最后以退出码 3 结束。网络或数据库的暂时失败会让命令以 1 退出，下次运行自动重试。
- 预算参数：`--max-minutes`、`--max-requests`、`--max-cu`、`--max-windows` 都是软上限。Alchemy 主采在页面之间检查，已提交页可单独恢复；SQD 补充/核验和持仓计算在分段或窗口之间检查，已开始的事务或请求可能超出预算。旧 SQD 主采路径按窗口检查，并报告 `budget_overrun_seconds`。本次手动全采没有注册定时任务或硬超时。
- 请求数按每次 HTTP 尝试计（含重试）；Alchemy 计算单元只按成功返回的调用估算。
- `status` 的 `lag_blocks` 用刚读取的最终确认高度计算，并给出读取时间 `head_observed_at_utc`；读不到时 `behind` 为 `unknown`，不会用旧高度代替。
- 连续进度以 MySQL 为准。日志由具体入口产生；手动历史入口写 JSONL。Agent 后台进程把采集事件（窗口提交、池子发现分段、暂停原因等，每个窗口一条，不含每次 529 重试）写入 `logs/agent-<run_id>.jsonl`；进程意外退出时，异常类名写入 `logs/agent-<run_id>.log`。正常进度主要保存在控制表中；暂停原因也写入运行记录的 `last_error.message`。
- `sync` 的 `quarantined` 只列本次新发现的问题，`quarantined_remaining` 是数据库中尚未处理的隔离窗口总数。旧隔离窗口在重启后仍使退出码为 3；没有可运行窗口但仍有隔离窗口时，`stopped` 为 `quarantined`，不会显示 `caught_up`。`coverage_complete` 表示连续水位是否覆盖本次的 `target_block`；预算用尽返回成功退出码只表示本轮正常停止，不代表整个任务完成。
- Portal 返回 HTTP 529（SQD 的 `rate_limit_error`/`overloaded`，公共 Portal 满载）或 429 时，按 `Retry-After` 等待后从最后收到的区块继续；连续 5 分钟没有任何成功响应才停止并报告“持续过载”。其他 5xx 和网络错误仍是连续 7 次失败后停止。失败不会当成空数据，也不会估算区块号。
- 补区块头时 SQD 失败，日志会记录 `block_headers: sqd_unavailable` 和原因。改用主节点需要每个区块一次请求；剩余请求预算不够时，本次运行暂停并报告 `BLOCK_HEADERS_UNAVAILABLE`，不消耗这些请求。已取得的区块头保留，续采时接着补。
- 窗口拆分时，日志里的 `reason` 说明原因：`event_limit` 表示读到 `at_block` 时累计 `held` 条，超过了 `event_limit`；`line_too_long` 表示单个区块的响应超过 32 MiB。
- 来源连接通过 `.env` 的 `SQD_API_KEY`、`SQD_PORTAL_URL` 等配置。套餐、流量和额度以实际账号及供应商当前规则为准，不能仅凭 HTTP 529 推断额度耗尽。程序有限重试后明确返回失败。

持仓与行情：

```powershell
cs holders --job bem --top 80             # 前 80 持有人，持仓数据截至 as_of_block
cs holders --job bem --at-block 45000000  # 历史某区块的排行（需在水位以内）
cs holders-verify --job bem --top 20      # 与链上 totalSupply、balanceOf 比对，退出码 3 表示不一致
cs market --job bem                       # 已有可选 CLI 功能，未接入采集 Agent
```

`market` 的价格、市值、成交量来自第三方，只作参考；链上价格（V2 储备或 V3 slot0）与 GeckoTerminal 相差超过代码阈值会提示。未收录时记录 listed=false；连接及限额按实际配置与接口响应处理。正常采集不要求执行行情和研究分析命令。

## 3. 定时运行

```powershell
powershell -ExecutionPolicy Bypass -File python\tools\register_sync_task.ps1
```

注册后每 10 分钟运行一次 `sync --max-minutes 9`。任务计划程序不会重叠启动；同时 MySQL `GET_LOCK` 保证同一任务只有一个进程。电脑休眠或重启后，会在下一个时间点补跑。删除定时任务：`Unregister-ScheduledTask -TaskName "ChainScope BEM sync" -Confirm:$false`。

## 4. 复查与重做

```powershell
cs recheck --job bem --sample 20      # 重新拉取已完成窗口，逐字段比对 Transfer 和 Swap；有变化就隔离并回退水位，退出码 3
cs redo --job bem                     # 把解析版本低于当前版本的窗口重置为待采集
cs redo --job bem --from-block X --to-block Y   # 指定范围：也放行被隔离的窗口
cs verify-job --job bem               # 只查 MySQL 内部：指纹、Swap 条数、同一区块的哈希和时间是否唯一
```

- 分工：`verify-job` 不访问外部数据源，检查库内自洽；`recheck` 重新拉取，检查外部数据是否与库内一致（区块号、区块哈希、时间、地址、金额，以及 Swap 的方向、数量、交易人、归属）。复查时如果某窗口的池子集合已经变了，它的 Swap 不比对，输出会写明。
- 最终确认区块的数据发生变化本不应出现。出现时窗口被隔离，原有记录不会被覆盖（`redo` 后重采仍会因内容冲突再次隔离）。请把 `window_diffs` 里该窗口的记录发给我，确认是哪个来源出错后再决定如何修正。
- 解析版本：Transfer 和 Swap 来自同一次请求，共用一个解析版本号；每个窗口记录实际运行的版本，`redo` 不带范围时只重置低于当前版本的窗口。

## 5. 备份与恢复演练

```powershell
mysqldump --single-transaction --routines --databases chainscope > backup\chainscope-YYYYMMDD.sql
mysql -e "CREATE DATABASE chainscope_restore"
# 把备份中的 `chainscope` 替换为 chainscope_restore 后导入，或用 Navicat 恢复到新库
$env:MYSQL_DATABASE = "chainscope_restore"; cs verify-job --job bem; cs status --job bem
Remove-Item Env:MYSQL_DATABASE
```

记录备份文件大小、恢复用时，以及 verify-job 结果为 `ok: true`。

## 6. 故障注入（强退恢复演练）

```powershell
foreach ($point in "after_fetch", "before_done", "before_commit", "after_commit") {
    $env:CHAINSCOPE_FAULT = $point
    cs sync --job bem --max-windows 1          # 进程在指定位置直接退出（退出码 75）
    Remove-Item Env:CHAINSCOPE_FAULT
    cs sync --job bem --max-windows 1          # 应自动恢复：recovered_abandoned 为 0 或 1
    cs verify-job --job bem                    # 必须 ok: true
}
```

## 7. 规模验收记录表

| # | 项目 | 命令或做法 | 记录 |
| --- | --- | --- | --- |
| 22 | 内存峰值 | `sync --trace-memory` 的 `memory_peak_mib`；离线基准 `python python\tools\bench_limits.py` | |
| 51 | 存储 | `cs report` 的 tables | |
| 52、53 | 查询耗时与索引 | `cs report` 的 queries；在 sync 运行时再测一次 | |
| 54 | 迁移耗时 | `Measure-Command { cs init-db }`（升级前先备份） | |
| 55 | 备份恢复 | 第 5 节 | |
| 56、65 | 持续运行 | 第 3 节运行 48 小时，期间 `status` 的 behind 都为 false | |
| 60、62 | 代表性窗口 | 选最密集的一天、空范围、铸币/销毁、一笔多日志的范围，用 `redo` 重做并对账 | |
| 61 | 全量回填 | 从部署区块 sync 到 caught_up，记录 elapsed_seconds 和 usage | |
| 63 | 强退恢复 | 第 6 节 | |
| 64 | 长时间停机 | 停 1 天后再运行 sync，确认自动补齐 | |
