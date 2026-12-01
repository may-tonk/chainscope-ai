# 数据库迁移

2026-11-30 核对，Memory 测试库为 `mem0004`，开发库为 `mem0002`，均运行 PostgreSQL 18.6。采集 MySQL 为 `0009`，网站 PostgreSQL 账户迁移链为 `0002`。Memory 独立使用 `research.memory_alembic_version`，官方 checkpoint 表单独维护。

## 执行入口

入口为 `python/migration_env/env.py`，版本脚本在并列的 `python/migrations`；路径由 `alembic.ini` 和 CLI 配置。新环境建库或显式升级前先核对目标数据库：

```powershell
.\.venv\Scripts\python.exe -B -m chainscope init-db
.\.venv\Scripts\python.exe -B -m chainscope check
```

`init-db` 是写操作，会创建指定库并沿版本链升级。已经就绪的数据库日常采集无需重复执行，聊天程序也不自动迁移。`check` 只读核对 RPC、数据库连接和结构，`schema_differences` 应为空。

## 版本职责

| 版本 | 主要变更 |
| --- | --- |
| `0001` | 批次、Transfer 和批次事件关联 |
| `0002` | `raw_directory` 可空，支持默认不归档 |
| `0003` | 长期任务、采集窗口、窗口关联和批次任务标识 |
| `0004` | 回执检查记录、金额排序辅助列和差异记录 |
| `0005` | DEX、Swap、持仓、标签及行情结构 |
| `0006` | 部署/终点区块、指纹版本和池子集合等兼容字段 |
| `0007` | `transfer_ingestion`、`pending_transfers`，区分分页暂存与正式数据 |
| `0008` | 区块头缓存、独立补充进度和 Swap 窗口 |
| `0009` | `agent_plans`、`agent_runs`、`agent_attempts`、`agent_events` |

`0009` 只描述新增的四张 Agent 表，不包含前面所有建表步骤。新建库、升级旧环境和部分旧版本恢复后的升级仍需要完整版本链。

## 已实现的网站账户迁移

`alembic.ini` 已有独立 `[webapp]` 配置：入口为 `python/webapp/migrations/env.py`，脚本位于 `python/webapp/migrations/versions/`。`webapp.db.database.migration_config()` 选择该配置；已有 CLI 入口使用 `alembic -n webapp`，不经过采集 MySQL 的 `init-db`。

| 账户版本 | 已有迁移职责 |
| --- | --- |
| `0001` | `app_users`、`auth_challenges`、`auth_sessions`、`auth_rate_limits`、`auth_events` 五张账户/认证表 |
| `0002` | 验证表增加密码重置用途、关联用户、外键/用途约束和索引 |

账户迁移使用独立迁移账号；普通运行账号用于网站日常读写。已实现的迁移入口检查目标库、账号、schema 权限与 TLS，拒绝超级管理员；账户 downgrade 仅允许测试库。网站启动不自动建表或升级，生产账户库装配与部署仍未完成。账户迁移不放入 `python/migrations/0001`～`0009`；Memory 会话迁移见下文，报告与任务迁移仍待实施。

## Memory 基础设施初始化

`python/tools/memory/prepare_memory_database.py --apply` 是独立的显式环境准备入口，使用现有 development/test profile 及各自迁移账号，校验目标库、非超级用户和 TLS 后创建 `research`、`research_checkpoint` 两个 schema。已有 schema 的所有者不匹配时拒绝接管。运行账号仅取得 schema USAGE、业务表读写与必要序列权限，不取得 CREATE 权限。

2026-11-16 初始化后 `research` 为空；2026-11-17 的会话表由下述 Memory 迁移创建。`research_checkpoint` 使用锁定的 `langgraph-checkpoint-postgres 3.2.0` 官方 `PostgresSaver.setup()` 显式初始化，其 `checkpoint_migrations` 与账户 `public.alembic_version` 独立。内部并发索引迁移使用独立 autocommit 连接，不放进聊天业务事务，网站启动不调用 setup。

```powershell
.\.venv\Scripts\python.exe -B python/tools/memory/prepare_memory_database.py --apply
```

2026-11-16 已在开发、测试两套库执行，运行账号的检查点写入、关闭连接后重新读取和测试 thread 清理通过，DDL 权限保持 false。未升级 PostgreSQL（仍为 18.6），未安装 pgvector，未修改 MySQL 原始事实或账户表结构。

2026-11-17 先完成工具归类，随后实施 Memory 业务迁移，未重跑 schema/checkpoint 初始化。

## Memory 会话业务迁移

`alembic.ini` 的 `[memory]` 入口指向 `python/chainscope_research/memory/migrations/`，版本表为 `research.memory_alembic_version`。`mem0001` 创建 `conversations`、`conversation_turns`、`conversation_messages`、`conversation_summaries` 四表；用户外键依赖已存在的 `public.app_users`。版本脚本固定 DDL，不导入会随业务变化的列映射。

```powershell
# 可先生成 SQL 审阅；升级显式执行，网站启动不迁移。
.\.venv\Scripts\python.exe -m alembic -n memory upgrade head --sql
.\.venv\Scripts\python.exe -m alembic -n memory -x profile=test upgrade head
.\.venv\Scripts\python.exe -m alembic -n memory upgrade head
```

迁移连接核对真实库、账号、TLS、schema 所有者和账户表前提，并使用事务级锁防止两个迁移同时执行。运行账号可以读写业务表、读取版本表，没有 schema CREATE 或版本表写权限。破坏性回退只允许 test profile，不能在开发库执行。

开发与测试库均已升级至 `mem0001`，业务表当前均为空。测试库原先没有账户表，本步先应用既有账户迁移至 `0002`；开发账户迁移及 checkpoint 初始化未重跑。真实 PostgreSQL 验证覆盖重复升级、并发发送、用户隔离、片段幂等、终态回滚、外键和级联删除，随机测试账号及会话均已清理。

账户重建测试的夹具已处理跨 schema 外键依赖：只在测试库已知 Memory 版本且四表无数据时，按 Memory → 账户顺序回退，结束后按账户 → Memory 顺序恢复。有业务行或未知版本时拒绝清理，不使用 DROP SCHEMA CASCADE。

## Memory 摘要运行迁移

2026-11-20 development/test 已升级至 `mem0002`。在原摘要表上增加结构化 document、schema/prompt/model 标识、来源摘要与作业引用；新增 `memory_jobs` 及 `checkpoint_cleanup`，不改动账户、MySQL 或官方 checkpoint 表结构。PG 保持 18.6。

`memory_jobs` 以会话、基础摘要版本和覆盖位置去重，并限制每个会话只有一个活动摘要任务。租约令牌、到期时间、累计调用次数和重试水位由事务维护。摘要提交与任务 succeeded 在同一个事务完成，新消息接收 revision 不受摘要更新影响。

会话 BEFORE DELETE 触发器在会话栅栏下收集关联主图/摘要图 thread_id，并写入没有父外键的清理表。会话及账户删除不会提前丢掉清理依据，后台使用官方 saver 删除快照；旧执行写回会被归属/修订/租约拒绝。运行账号继续无 schema CREATE 权限，网站启动只检查 `mem0002`，不迁移。

此前 `mem0001` 段落描述的是当时的初始化状态；当前开发库已有明确标注的验收会话，不能再把业务表当作空表清理。测试夹具只按随机用户 UUID 清理自有数据，并通过官方 saver 消费其删除清理记录；账户重建夹具只接受已知版本且全部相关业务表为空。

## 长期记忆版本与自动提取

`mem0003` 创建跨会话记忆、版本、来源、实体、删除抑制和索引 Outbox。`mem0004` 扩展 `research.memory_jobs` 以登记 `extract_memory`，用用户、代次、会话和轮次唯一约束防止重复登记，并在 `research.memory_user_state` 增加并发复核使用的 `memory_revision`。提取成功的作业保存裁决结果，原文定位保存在来源记录中。开启自动提取时网站与 Worker 都要求 `mem0004`。服务启动只检查版本，迁移仍需显式执行。

## 保留与兼容

- `models.py` 与 `agent_models.py` 描述当前期望结构，改 Python 类型定义不会自动改变数据库。
- 已执行版本保留原样，结构变化新增迁移；采集 MySQL 的破坏性 downgrade 被禁用。采集、账户和预留研究迁移不合并。
- 原始 uint256 金额使用规范字符串完整保存；持仓缓存的 `DECIMAL(65,0)` 有独立范围限制，超限拒绝累计。
- `0008` 仍可使用原 CLI 采集和只读进度检查；完整 Agent 要求 `0009` 和四张控制表。
- `sql/migration-0001.sql` 是历史初始导出，不是当前完整建库入口。

升级恢复点、结构核对和历史数据验证分别记录。测试使用随机临时库，不通过降级正式库做迁移实验，见 [MySQL 测试](mysql-tests.md)。
