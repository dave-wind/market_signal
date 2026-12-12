# 数据库结构与无损迁移

建表语句统一放在 `scripts/sql/`，由 `market_signal/db_schema.py` 解析为 Pydantic 模型并校验实际结构。业务数据继续存入 MySQL；查询接口、评级历史和后台任务使用同一数据库。`db init` 只创建缺失表，遇到旧结构会提示显式迁移，不在服务启动时自动改表。

## 表规范

- `id bigint unsigned AUTO_INCREMENT` 为主键，UUID、内容哈希和组合业务标识保留为 `uniq_` 唯一索引；普通索引使用 `idx_` 前缀。
- 表与字段带中文注释；表注释保留项目归属标记，迁移拒绝不属于项目的表、未知字段和业务类型转换。
- `create_time`、`update_time` 使用 `datetime(6)`，数据库连接统一为 UTC，后者随实际更新变化。它们是数据库审计时间；行情时间、公布时间、首次可见时间和评级发布时间仍各自保存，用于时点分析。
- 不建立物理外键。关联字段与索引保留，写入流程使用 Pydantic 校验、事务和业务唯一约束；`db validate-schema` 额外检查逻辑关联是否存在孤儿记录。
- 关注名单使用 `is_deleted` 软删除并保留原 `active` 字段。重新关注恢复记录，不丢弃首次创建时间。不可变研究历史没有删除入口。

原 `msr_v1_resource.revision_id` 在物理表中改为 `id`，已有数字与自增序列保留。接口和 Pydantic 继续使用 `revision_id`；历史引用值保持一致。任务表的原 `created_at/updated_at` 改为统一审计字段，但任务接口仍返回原字段名及原时间。此次变更不修改评级算法与模型版本。

`sql-style/2.1` 在现有任务表增加可空的 `task_json`：NULL 为原实时任务，非空时由 Pydantic 校验历史重算参数。继续沿用任务编号、租约、重试及结果引用；没有另建一套任务表。原任务和研究历史保持不变。

## 迁移命令

在已配置数据库凭证的本地环境执行：

```powershell
.\research.cmd db migrate-style
.\research.cmd db migrate-style --apply --backup-dir work/db-backups/<本次唯一目录>
.\research.cmd db validate-schema
```

第一条仅输出方案。应用前先暂停本项目的采集计划、API 和任务执行器，确认没有排队、执行中或等待重试的任务。迁移还会获取数据库级命名锁，防止与任务写入器同时执行。

应用时先生成一致性备份，包含原始建表语句、逐表压缩数据、行数及 SHA-256，再执行 DDL。完成后逐项比较所有原字段，覆盖业务标识、完整研究 JSON、原始时间戳、评级与历史版本，并校验结构和逻辑关联。迁移结果写入备份目录及 `msr_v1_schema_migration`。旧表新增的审计字段记录真实迁移时间，不冒充历史观测时间。重复应用无变化时不再修改结构。

MySQL DDL 会隐式提交，整次迁移无法用事务回滚。失败时保持写入器停止，保留备份和执行方案；先检查现场，再基于剩余差异继续迁移。备份恢复工具只允许恢复到空的 `quant_style_restore_test_*` 隔离库；生产恢复应先在隔离库核验，再安排停机恢复，不自动覆盖正在运行的库。

## 验证

`tests/test_db_migration.py` 覆盖版本号保留、重复执行、未知结构拒绝及恢复目标保护。`work/verify_sql_style_migration.py` 用真实库的一致性备份在隔离库验证恢复、迁移、逐行哈希、公共接口及关注名单恢复；`work/verify_job_store.py` 验证并发入队、租约与重试，`work/verify_rating_history_store.py` 验证日级历史、版本边界和异常源隔离。隔离测试不调用 AI，也不产生交易。
