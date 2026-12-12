CREATE TABLE IF NOT EXISTS `msr_v1_rating_publication` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `resource_revision` bigint unsigned not null COMMENT '原始研究资源版本 ID',
  `resource_key` varchar(160) not null COMMENT '研究资源业务键',
  `payload_sha256` char(64) not null COMMENT '原始内容指纹 SHA256',
  `first_seen_at` datetime(6) not null COMMENT '来源首次入库时刻，UTC',
  `indexed_at` datetime(6) not null COMMENT '历史索引建立时刻，UTC',
  `eligible` tinyint(1) not null COMMENT '是否纳入历史展示，0 否，1 是',
  `index_issue` varchar(200) null COMMENT '未纳入索引的原因',
  `published_at` datetime(6) null COMMENT '原始研究生成时刻，UTC',
  `available_at` datetime(6) null COMMENT '首次实际可见时刻，UTC',
  `research_date` date null COMMENT '首次可见时刻对应的纽约研究日期',
  `source_session` date null COMMENT '价格数据截止的纽约交易日',
  `model_version` varchar(64) null COMMENT '研究模型版本',
  `model_name` varchar(100) null COMMENT '生成研究的模型名称',
  `slot` varchar(10) null COMMENT '研究版次 pre/close/query',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_rating_publication_business` (`resource_revision`),
  KEY `idx_history_date` (`research_date`,`available_at`),
  KEY `idx_history_version` (`model_version`,`research_date`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='评级出版记录 [market_signal:rating_history:publication:v1]';

CREATE TABLE IF NOT EXISTS `msr_v1_rating_card` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `resource_revision` bigint unsigned not null COMMENT '原始研究资源版本 ID',
  `symbol` varchar(24) not null COMMENT '标的业务代码',
  `name` varchar(200) not null COMMENT '标的显示名称',
  `scope` varchar(10) not null COMMENT '研究范围 market/sector/stock',
  `grade` tinyint null COMMENT '评级档位 1 至 5，NULL 表示资料不足',
  `card_json` longtext not null COMMENT '该版本的原样评级、理由和反证条件',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_rating_card_business` (`resource_revision`,`symbol`),
  KEY `idx_history_symbol` (`symbol`,`resource_revision`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='出版记录中的标的评级 [market_signal:rating_history:card:v1]';

CREATE TABLE IF NOT EXISTS `msr_v1_rating_day` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `research_date` date not null COMMENT '首次可见时刻对应的纽约研究日期',
  `symbol` varchar(24) not null COMMENT '标的业务代码',
  `model_version` varchar(64) not null COMMENT '研究模型版本',
  `resource_revision` bigint unsigned not null COMMENT '原始研究资源版本 ID',
  `available_at` datetime(6) not null COMMENT '首次实际可见时刻，UTC',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC；迁移旧行按迁移时刻初始化',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_rating_day_business` (`research_date`,`symbol`,`model_version`),
  KEY `idx_history_day_symbol` (`symbol`,`research_date`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='每日评级版本指针 [market_signal:rating_history:day:v1]';
