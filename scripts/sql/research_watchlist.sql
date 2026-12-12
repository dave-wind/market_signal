CREATE TABLE IF NOT EXISTS `msr_v1_watch_symbol` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `symbol` varchar(24) not null COMMENT '标的业务代码',
  `name` varchar(200) not null COMMENT '标的显示名称',
  `active` tinyint(1) not null COMMENT '是否启用跟踪，0 否，1 是',
  `is_deleted` tinyint(1) unsigned NOT NULL DEFAULT 0 COMMENT '逻辑删除：0 正常，1 已删除',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_watch_symbol_business` (`symbol`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COMMENT='本机研究关注标的 [market_signal:watch_symbol:v1]';
