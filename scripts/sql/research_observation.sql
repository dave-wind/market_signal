CREATE TABLE IF NOT EXISTS `msr_v1_schedule_slot` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `market_date` date not null COMMENT '业务对应的市场日期',
  `slot_key` varchar(64) not null COMMENT '采样窗口业务编号',
  `scheduled_at_utc` datetime(6) not null COMMENT '计划采样时刻，UTC',
  `expires_at_utc` datetime(6) not null COMMENT '采样窗口截止时刻，UTC',
  `slot_status` varchar(16) not null default 'pending' COMMENT '采样状态 pending/captured/partial/missed',
  `context_id` char(64) COMMENT '快照业务标识 SHA256',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_schedule_slot_business` (`market_date`,`slot_key`),
  KEY `idx_slot_expiry` (`slot_status`,`expires_at_utc`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='定时采样窗口 [market_signal:research:v1:schedule_slot]';

CREATE TABLE IF NOT EXISTS `msr_v1_forward_outcome` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `market_date` date not null COMMENT '业务对应的市场日期',
  `slot_key` varchar(64) not null COMMENT '采样窗口业务编号',
  `horizon` tinyint unsigned not null COMMENT '评估间隔的交易日数',
  `model_version` varchar(100) not null COMMENT '研究模型版本',
  `status` varchar(16) not null COMMENT '业务状态',
  `target_date` date COMMENT '评估目标交易日',
  `evaluated_at_utc` datetime(6) not null COMMENT '实际评估时刻，UTC',
  `excess_vs_sector_pp` double COMMENT '相对行业的收益差，百分点',
  `excess_vs_market_pp` double COMMENT '相对市场的收益差，百分点',
  `sector_excess_vs_market_pp` double COMMENT '行业相对市场的收益差，百分点',
  `detail_json` longtext not null COMMENT '原始明细与计算依据',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_forward_outcome_business` (`market_date`,`slot_key`,`horizon`,`model_version`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='后续表现评估 [market_signal:research:v1:forward_outcome]';
