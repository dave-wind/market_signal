CREATE TABLE IF NOT EXISTS `msr_v1_schema_migration` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `version` varchar(64) NOT NULL COMMENT '数据库结构迁移版本',
  `ddl_sha256` char(64) NOT NULL COMMENT '目标建表定义指纹 SHA256',
  `backup_path` varchar(500) NOT NULL COMMENT '本机迁移前备份路径，不含连接凭证',
  `report_json` longtext NOT NULL COMMENT '迁移与校验摘要',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_schema_migration_version` (`version`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='数据库结构迁移记录 [market_signal:schema_migration:v2]';
