-- P5-J9 回滚脚本：把 source_interview_id 的唯一性从
-- (user_id, source_interview_id) 恢复到全局 source_interview_id，
-- 以配合 pre-j9 的 business 镜像（旧代码的 ON CONFLICT (source_interview_id)）。
--
-- 用法（停机窗口内）：
--   psql -v ON_ERROR_STOP=1 -f V3__per_user_source_interview_rollback.sql
-- 然后启动 pre-j9 business 镜像。
--
-- 前置条件：库中不能存在跨用户重复的 source_interview_id。新版本允许两个用户
-- 各自持有同一场次的计划；旧版本的全局唯一键无法表达这种数据。脚本先检查，
-- 有重复就中止，要求人工合并/删除后再回滚（宁可回滚失败，也不静默丢数据）。
--
-- 注意：脚本最后删掉 flyway_schema_history 的 V3 行。旧镜像的 classpath 只有
-- V1/V2，不删这一行 Flyway validate 会报「已应用的迁移在本地不存在」。
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM learning_plan
        GROUP BY source_interview_id
        HAVING count(DISTINCT user_id) > 1
    ) THEN
        RAISE EXCEPTION '回滚中止：learning_plan 存在跨用户重复的 source_interview_id，请先人工合并/删除';
    END IF;
    IF EXISTS (
        SELECT 1 FROM learning_plan_skip
        GROUP BY source_interview_id
        HAVING count(DISTINCT user_id) > 1
    ) THEN
        RAISE EXCEPTION '回滚中止：learning_plan_skip 存在跨用户重复的 source_interview_id';
    END IF;
END $$;

ALTER TABLE learning_plan
    DROP CONSTRAINT uq_learning_plan_user_source_interview;
ALTER TABLE learning_plan
    ADD CONSTRAINT uq_learning_plan_source_interview UNIQUE (source_interview_id);

ALTER TABLE learning_plan_skip
    DROP CONSTRAINT uq_learning_plan_skip_user_source_interview;
ALTER TABLE learning_plan_skip
    ADD CONSTRAINT uq_learning_plan_skip_source_interview UNIQUE (source_interview_id);

-- 旧镜像只认识 V1/V2；不删这一行，Flyway validate 会失败。
DELETE FROM flyway_schema_history WHERE version = '3';
