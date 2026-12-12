-- 数据库设计不要有外键，按这样的风格设计数据库表：
CREATE TABLE IF NOT EXISTS `ivision_line_station` (
  `id` bigint NOT NULL AUTO_INCREMENT COMMENT '主键id',
  `station_id` varchar(128) NOT NULL COMMENT '站点唯一标识（workshop_line_station），与 ivision_inference_data.station 一致',
  `workshop` varchar(10) NOT NULL COMMENT '车间',
  `line` varchar(64) NOT NULL COMMENT '线体',
  `station` varchar(64) NOT NULL COMMENT '工位站点',
  `notifiers` varchar(1024) DEFAULT '' COMMENT '通知者使用逗号分隔 支持多人通知',
  `emails` varchar(1024) DEFAULT '' COMMENT '通知者使用逗号分隔 支持多人通知',
  `nickname` varchar(300) DEFAULT '' COMMENT '站点别名',
  `link` varchar(400) DEFAULT '' COMMENT '站点文档连接',
  `ip` varchar(100) DEFAULT '' COMMENT '站点IP',
  `is_activate` varchar(1) DEFAULT '0' COMMENT '状态 0:未激活 1:激活',
  `is_deleted` tinyint(1) unsigned NOT NULL DEFAULT 0 COMMENT '逻辑删除：0-正常，1-已删除',
  `inference_group_chat_id` VARCHAR(128) NOT NULL DEFAULT '' COMMENT '推理报警飞书群ID(chat_id)',
  `create_time` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  `update_time` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uniq_station_id` (`station_id`),
  UNIQUE KEY `uniq_workshop_line_station` (`workshop`,`line`,`station`)
) ENGINE=InnoDB AUTO_INCREMENT=1 DEFAULT CHARSET=utf8mb4 COMMENT='ivision 线体工位映射表';