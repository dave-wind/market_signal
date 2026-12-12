CREATE TABLE IF NOT EXISTS msr_v1_schedule_slot (
    market_date DATE NOT NULL,
    slot_key VARCHAR(64) NOT NULL,
    scheduled_at_utc DATETIME(6) NOT NULL,
    expires_at_utc DATETIME(6) NOT NULL,
    slot_status VARCHAR(16) NOT NULL DEFAULT 'pending',
    context_id CHAR(64),
    PRIMARY KEY (market_date, slot_key),
    INDEX msr_slot_expiry (slot_status, expires_at_utc),
    FOREIGN KEY (context_id) REFERENCES msr_v1_context (context_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:research:v1:schedule_slot';

CREATE TABLE IF NOT EXISTS msr_v1_forward_outcome (
    market_date DATE NOT NULL,
    slot_key VARCHAR(64) NOT NULL,
    horizon TINYINT UNSIGNED NOT NULL,
    model_version VARCHAR(100) NOT NULL,
    status VARCHAR(16) NOT NULL,
    target_date DATE,
    evaluated_at_utc DATETIME(6) NOT NULL,
    excess_vs_sector_pp DOUBLE,
    excess_vs_market_pp DOUBLE,
    sector_excess_vs_market_pp DOUBLE,
    detail_json LONGTEXT NOT NULL,
    PRIMARY KEY (market_date, slot_key, horizon, model_version),
    FOREIGN KEY (market_date, slot_key) REFERENCES msr_v1_schedule_slot (market_date, slot_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:research:v1:forward_outcome';
