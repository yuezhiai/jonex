-- ============================================================================
-- task_center.tasks.task_source 增加「任务中心控制台手动执行」（2026-11-24）
--
-- 背景：`task_source` 的取值是跨进程契约（运行方填、管理方存原码、前端按码映射），
-- 列上带 CHECK 约束。此前只有知识库四个接入入口；任务中心控制台点「执行」建的
-- 实例**不是运行方发起的**，一直留 NULL（与定时触发同档），导致
--   · 来源筛选筛不到手动执行的任务；
--   · 只能靠 created_by 猜「是不是人点的」。
--
-- 改动：约束里增加 `task_center.task.manual_run`。协议层 `TASK_SOURCES` 与
-- `capabilities/task_center/models/execution.py` 的同名 CHECK 已同步。
--
-- 幂等：先 DROP IF EXISTS 再 ADD，重复执行安全。
-- 顺序：先执行本文件再起新服务 —— 新代码给手动执行写这个值，约束没放开会插值被拒。
-- ============================================================================
BEGIN;

ALTER TABLE task_center.tasks
    DROP CONSTRAINT IF EXISTS ck_tc_task_source;

ALTER TABLE task_center.tasks
    ADD CONSTRAINT ck_tc_task_source CHECK (
        (task_source)::text = ANY (
            (ARRAY[
                'knowledge_base.file.manual_upload'::character varying,
                'knowledge_base.file.api_pull'::character varying,
                'knowledge_base.file.api_push'::character varying,
                'knowledge_base.file.storage_upload'::character varying,
                'knowledge_base.semantic.publish'::character varying,
                'knowledge_base.semantic.managed'::character varying,
                'task_center.task.manual_run'::character varying
            ])::text[]
        )
    );

COMMIT;
