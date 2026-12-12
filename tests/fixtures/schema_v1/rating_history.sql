CREATE TABLE IF NOT EXISTS msr_v1_rating_publication (
    resource_revision BIGINT UNSIGNED PRIMARY KEY,
    resource_key VARCHAR(160) NOT NULL,
    payload_sha256 CHAR(64) NOT NULL,
    first_seen_at DATETIME(6) NOT NULL,
    indexed_at DATETIME(6) NOT NULL,
    eligible BOOLEAN NOT NULL,
    index_issue VARCHAR(200) NULL,
    published_at DATETIME(6) NULL,
    available_at DATETIME(6) NULL,
    research_date DATE NULL,
    source_session DATE NULL,
    model_version VARCHAR(64) NULL,
    model_name VARCHAR(100) NULL,
    slot VARCHAR(10) NULL,
    INDEX history_date (research_date,available_at),
    INDEX history_version (model_version,research_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:rating_history:publication:v1';

CREATE TABLE IF NOT EXISTS msr_v1_rating_card (
    resource_revision BIGINT UNSIGNED NOT NULL,
    symbol VARCHAR(24) NOT NULL,
    name VARCHAR(200) NOT NULL,
    scope VARCHAR(10) NOT NULL,
    grade TINYINT NULL,
    card_json LONGTEXT NOT NULL,
    PRIMARY KEY (resource_revision,symbol),
    INDEX history_symbol (symbol,resource_revision),
    FOREIGN KEY (resource_revision) REFERENCES msr_v1_rating_publication(resource_revision)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:rating_history:card:v1';

CREATE TABLE IF NOT EXISTS msr_v1_rating_day (
    research_date DATE NOT NULL,
    symbol VARCHAR(24) NOT NULL,
    model_version VARCHAR(64) NOT NULL,
    resource_revision BIGINT UNSIGNED NOT NULL,
    available_at DATETIME(6) NOT NULL,
    PRIMARY KEY (research_date,symbol,model_version),
    INDEX history_day_symbol (symbol,research_date),
    FOREIGN KEY (resource_revision,symbol) REFERENCES msr_v1_rating_card(resource_revision,symbol)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:rating_history:day:v1';
