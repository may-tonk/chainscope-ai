"""Memory 后台任务目录，负责执行作业并管理执行生命周期。

summary 已注册会话摘要、checkpoint 清理及 PG 补漏扫描任务，管理领取、租约、
累计预算、重试退避、失败记录及分块 checkpoint 恢复。
业务判断复用 services，持久作业和 Outbox 状态通过 storage 保存；
任务重复投递、迟到或重试时，仍需核对业务版本和用户记忆代次。
导入本包不创建队列客户端、不投递任务，也不自动启动 Worker。
正式入口在 python/tools/memory/run_memory_worker.py；长期提取和索引任务后续接入。
"""
