-- P5-J9：source_interview_id 的唯一性按 user_id 收敛。
--
-- 全局唯一会让任何知道他人 interview_id 的用户先建计划 / 先写 skip，从而让
-- 真实用户的 interview.finalized 静默命中 EXISTING / SKIPPED（跨用户抢占）。
-- 业务库没有 interviews 表，无法校验归属；把唯一键收敛到
-- (user_id, source_interview_id)：同一用户同一场次仍然幂等，不同用户互不影响。
ALTER TABLE learning_plan
    DROP CONSTRAINT uq_learning_plan_source_interview;

ALTER TABLE learning_plan
    ADD CONSTRAINT uq_learning_plan_user_source_interview
        UNIQUE (user_id, source_interview_id);

ALTER TABLE learning_plan_skip
    DROP CONSTRAINT uq_learning_plan_skip_source_interview;

ALTER TABLE learning_plan_skip
    ADD CONSTRAINT uq_learning_plan_skip_user_source_interview
        UNIQUE (user_id, source_interview_id);
