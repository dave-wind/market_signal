CREATE TABLE IF NOT EXISTS `msr_v1_resource` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `resource_key` varchar(160) not null COMMENT '研究资源业务键',
  `first_seen_at_utc` datetime(6) not null COMMENT '版本首次入库时刻，UTC，不因缓存刷新而改变',
  `checked_at_utc` datetime(6) not null COMMENT '版本最近核对时刻，UTC',
  `source_as_of_utc` datetime(6) COMMENT '原始数据截止时刻，UTC',
  `payload_sha256` char(64) not null COMMENT '原始内容指纹 SHA256',
  `payload_json` longtext not null COMMENT '原始结构化研究数据，保留来源时间',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  KEY `idx_resource_latest` (`resource_key`,`id`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='不可变研究资源版本 [market_signal:research:v1:resource]';
