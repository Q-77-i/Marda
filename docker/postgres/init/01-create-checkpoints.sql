-- PG 初始化：业务库与 checkpoint 库分开（升级方案 §4.1.1）
--
-- 为什么不放一个库：checkpoint 是**过程状态**（按场次产生、量大、要按保留策略删），
-- 业务库是**用户资产**（小、要备份、要事务）。合成一个库，「删一场的快照」会和
-- 「删一个用户的报告」互相牵连；备份与恢复的粒度也对不上。
--
-- 只在数据卷**首次初始化**时执行（PG 官方镜像的 initdb.d 机制）。
CREATE DATABASE marda_checkpoints;  -- owner = current_user（POSTGRES_USER，支持自定义）
