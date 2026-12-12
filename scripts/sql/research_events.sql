CREATE TABLE IF NOT EXISTS `msr_v1_research_fact` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `fact_key` char(64) NOT NULL COMMENT '同一来源事实的稳定业务键',
  `version` int unsigned NOT NULL COMMENT '事实版本，修正与撤回追加保存',
  `kind` varchar(16) NOT NULL COMMENT '宏观发布或新闻文稿',
  `subject` varchar(64) NOT NULL COMMENT '指标代码或行情标的',
  `available_at` datetime(6) NOT NULL COMMENT '本版本本机首次可用时刻，UTC',
  `payload_sha256` char(64) NOT NULL COMMENT '排除轮询时刻后的内容指纹',
  `payload_json` longtext NOT NULL COMMENT '标准化事实及保留的来源字段',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_fact_version` (`fact_key`,`version`),
  KEY `idx_fact_visible` (`kind`,`available_at`,`id`),
  KEY `idx_fact_subject` (`subject`,`available_at`,`id`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='不可变事实及来源修订 [market_signal:research:v1:fact]';

CREATE TABLE IF NOT EXISTS `msr_v1_research_event` (
  `id` bigint unsigned NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  `event_key` char(64) NOT NULL COMMENT '归并后的事件业务键',
  `resource_revision` bigint unsigned NOT NULL COMMENT '事件不可变资源版本ID',
  `fact_id` bigint unsigned NOT NULL COMMENT '对应事实版本ID',
  `subject` varchar(64) NOT NULL COMMENT '直接或推断关联的研究对象',
  `category` varchar(32) NOT NULL COMMENT '事件类别',
  `available_at` datetime(6) NOT NULL COMMENT '本事件解释首次提交时刻，UTC',
  `create_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT '记录创建时间，UTC',
  `update_time` datetime(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6) COMMENT '记录更新时间，UTC',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_event_member` (`event_key`,`resource_revision`,`fact_id`,`subject`),
  KEY `idx_event_subject` (`subject`,`available_at`,`resource_revision`),
  KEY `idx_event_visible` (`available_at`,`resource_revision`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='事件检索与事实关联索引 [market_signal:research:v1:event]';
