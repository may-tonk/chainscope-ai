"""Memory 持久化访问目录，封装数据库、检索索引和图状态的具体读写。

已有 database 的连接/迁移身份检查、tables 的会话列映射，
以及 conversations 的用户隔离、幂等接收、片段追加、终态和删除事务。
已有 summaries 的摘要来源/版本事务、jobs 的租约及有限重试，以及 checkpoints 的
官方异步 saver 适配、JSON 状态与删除栅栏。
memories 已实现长期记忆版本、来源、删除和同事务 Outbox 登记。
outbox 提供扫描、领取、续租和了结；qdrant_index 封装真实索引点与候选查询。
PostgreSQL 是业务状态的权威来源，Qdrant 索引应可由业务记录重新构建。
本层按 services 的业务要求执行读写，不调用模型，也不反向依赖业务服务。
导入本包不创建连接、表、索引或迁移；结构变更由显式迁移入口管理。
会话结构由 mem0001 创建，摘要运行结构由 mem0002 增加；网站已接入本存储。
"""
