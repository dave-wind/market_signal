CREATE TABLE IF NOT EXISTS `msr_v1_context` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `context_id` char(64) not null COMMENT '快照业务标识 SHA256',
  `as_of_utc` datetime(6) not null COMMENT '研究观测时刻，UTC',
  `market_date` date not null COMMENT '业务对应的市场日期',
  `mode` varchar(32) not null COMMENT '研究运行模式',
  `data_status` varchar(32) not null COMMENT '数据可用状态',
  `payload_json` longtext not null COMMENT '原始结构化研究数据，保留来源时间',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_context_business` (`context_id`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='行情与研究快照 [market_signal:research:v1:context]';

CREATE TABLE IF NOT EXISTS `msr_v1_observation` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `context_id` char(64) not null COMMENT '快照业务标识 SHA256',
  `ordinal_no` int unsigned not null COMMENT '同一快照中的记录序号',
  `category` varchar(32) not null COMMENT '指标或事件类别',
  `series_key` varchar(100) not null COMMENT '指标序列标识',
  `session_key` varchar(32) COMMENT '交易时段标识',
  `observed_at_utc` datetime(6) COMMENT '来源观测时刻，UTC',
  `period_date` date COMMENT '数据统计期日期',
  `value_num` double COMMENT '指标数值，NULL 表示缺失',
  `unit` varchar(64) COMMENT '指标单位',
  `freshness` varchar(48) COMMENT '来源时效状态',
  `source_name` varchar(255) COMMENT '数据来源名称',
  `detail_json` longtext not null COMMENT '原始明细与计算依据',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_observation_business` (`context_id`,`ordinal_no`),
  KEY `idx_observation_series_time` (`series_key`,`observed_at_utc`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='快照指标观测 [market_signal:research:v1:observation]';

CREATE TABLE IF NOT EXISTS `msr_v1_event` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `context_id` char(64) not null COMMENT '快照业务标识 SHA256',
  `ordinal_no` int unsigned not null COMMENT '同一快照中的记录序号',
  `category` varchar(24) not null COMMENT '指标或事件类别',
  `title` text not null COMMENT '标题',
  `observed_at_utc` datetime(6) COMMENT '来源观测时刻，UTC',
  `event_date` date COMMENT '事件所属日期',
  `source_name` varchar(255) COMMENT '数据来源名称',
  `source_url` text COMMENT '来源原文地址',
  `detail_json` longtext not null COMMENT '原始明细与计算依据',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_event_business` (`context_id`,`ordinal_no`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='快照事件与资讯 [market_signal:research:v1:event]';

CREATE TABLE IF NOT EXISTS `msr_v1_report` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `report_hash` char(64) not null COMMENT '报告内容业务标识 SHA256',
  `report_key` varchar(100) not null COMMENT '报告业务编号',
  `title` text not null COMMENT '标题',
  `as_of_utc` datetime(6) not null COMMENT '研究观测时刻，UTC',
  `market_date` date COMMENT '业务对应的市场日期',
  `file_name` text COMMENT '来源文件名称',
  `file_sha256` char(64) COMMENT '原文件指纹 SHA256',
  `page_count` int unsigned COMMENT '报告页数',
  `publication_date` date COMMENT '来源报告发布日期',
  `summary` text not null COMMENT '报告摘要',
  `payload_json` longtext not null COMMENT '原始结构化研究数据，保留来源时间',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_report_business` (`report_hash`),
  KEY `idx_report_key_time` (`report_key`,`as_of_utc`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='宏观报告归档 [market_signal:research:v1:report]';

CREATE TABLE IF NOT EXISTS `msr_v1_evidence` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `report_hash` char(64) not null COMMENT '报告内容业务标识 SHA256',
  `evidence_key` varchar(100) not null COMMENT '报告内证据编号',
  `evidence_kind` varchar(32) not null COMMENT '证据类型',
  `statement_text` text not null COMMENT '研究陈述',
  `source_name` varchar(255) not null COMMENT '数据来源名称',
  `source_url` text not null COMMENT '来源原文地址',
  `observed_at_utc` datetime(6) COMMENT '来源观测时刻，UTC',
  `page_number` int unsigned COMMENT '来源页码',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_evidence_business` (`report_hash`,`evidence_key`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='报告证据 [market_signal:research:v1:evidence]';

CREATE TABLE IF NOT EXISTS `msr_v1_hypothesis` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `report_hash` char(64) not null COMMENT '报告内容业务标识 SHA256',
  `hypothesis_key` varchar(100) not null COMMENT '报告内研究假设编号',
  `statement_text` text not null COMMENT '研究陈述',
  `falsifier` text not null COMMENT '可观察的反证条件',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_hypothesis_business` (`report_hash`,`hypothesis_key`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='报告研究假设 [market_signal:research:v1:hypothesis]';

CREATE TABLE IF NOT EXISTS `msr_v1_hypothesis_evidence` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `report_hash` char(64) not null COMMENT '报告内容业务标识 SHA256',
  `hypothesis_key` varchar(100) not null COMMENT '报告内研究假设编号',
  `evidence_key` varchar(100) not null COMMENT '报告内证据编号',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_hypothesis_evidence_business` (`report_hash`,`hypothesis_key`,`evidence_key`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='假设与证据关联 [market_signal:research:v1:hypothesis_evidence]';
