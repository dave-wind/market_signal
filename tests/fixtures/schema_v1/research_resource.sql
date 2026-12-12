CREATE TABLE IF NOT EXISTS msr_v1_resource (
    revision_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    resource_key VARCHAR(160) NOT NULL,
    first_seen_at_utc DATETIME(6) NOT NULL,
    checked_at_utc DATETIME(6) NOT NULL,
    source_as_of_utc DATETIME(6),
    payload_sha256 CHAR(64) NOT NULL,
    payload_json LONGTEXT NOT NULL,
    PRIMARY KEY (revision_id),
    INDEX msr_resource_latest (resource_key, revision_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:research:v1:resource';
