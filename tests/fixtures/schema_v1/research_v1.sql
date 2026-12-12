CREATE TABLE IF NOT EXISTS msr_v1_context (
    context_id CHAR(64) PRIMARY KEY,
    as_of_utc DATETIME(6) NOT NULL,
    market_date DATE NOT NULL,
    mode VARCHAR(32) NOT NULL,
    data_status VARCHAR(32) NOT NULL,
    payload_json LONGTEXT NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:research:v1:context';

CREATE TABLE IF NOT EXISTS msr_v1_observation (
    context_id CHAR(64) NOT NULL,
    ordinal_no INT UNSIGNED NOT NULL,
    category VARCHAR(32) NOT NULL,
    series_key VARCHAR(100) NOT NULL,
    session_key VARCHAR(32),
    observed_at_utc DATETIME(6),
    period_date DATE,
    value_num DOUBLE,
    unit VARCHAR(64),
    freshness VARCHAR(48),
    source_name VARCHAR(255),
    detail_json LONGTEXT NOT NULL,
    PRIMARY KEY (context_id, ordinal_no),
    INDEX msr_observation_series_time (series_key, observed_at_utc),
    FOREIGN KEY (context_id) REFERENCES msr_v1_context (context_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:research:v1:observation';

CREATE TABLE IF NOT EXISTS msr_v1_event (
    context_id CHAR(64) NOT NULL,
    ordinal_no INT UNSIGNED NOT NULL,
    category VARCHAR(24) NOT NULL,
    title TEXT NOT NULL,
    observed_at_utc DATETIME(6),
    event_date DATE,
    source_name VARCHAR(255),
    source_url TEXT,
    detail_json LONGTEXT NOT NULL,
    PRIMARY KEY (context_id, ordinal_no),
    FOREIGN KEY (context_id) REFERENCES msr_v1_context (context_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:research:v1:event';

CREATE TABLE IF NOT EXISTS msr_v1_report (
    report_hash CHAR(64) PRIMARY KEY,
    report_key VARCHAR(100) NOT NULL,
    title TEXT NOT NULL,
    as_of_utc DATETIME(6) NOT NULL,
    market_date DATE,
    file_name TEXT,
    file_sha256 CHAR(64),
    page_count INT UNSIGNED,
    publication_date DATE,
    summary TEXT NOT NULL,
    payload_json LONGTEXT NOT NULL,
    INDEX msr_report_key_time (report_key, as_of_utc)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:research:v1:report';

CREATE TABLE IF NOT EXISTS msr_v1_evidence (
    report_hash CHAR(64) NOT NULL,
    evidence_key VARCHAR(100) NOT NULL,
    evidence_kind VARCHAR(32) NOT NULL,
    statement_text TEXT NOT NULL,
    source_name VARCHAR(255) NOT NULL,
    source_url TEXT NOT NULL,
    observed_at_utc DATETIME(6),
    page_number INT UNSIGNED,
    PRIMARY KEY (report_hash, evidence_key),
    FOREIGN KEY (report_hash) REFERENCES msr_v1_report (report_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:research:v1:evidence';

CREATE TABLE IF NOT EXISTS msr_v1_hypothesis (
    report_hash CHAR(64) NOT NULL,
    hypothesis_key VARCHAR(100) NOT NULL,
    statement_text TEXT NOT NULL,
    falsifier TEXT NOT NULL,
    PRIMARY KEY (report_hash, hypothesis_key),
    FOREIGN KEY (report_hash) REFERENCES msr_v1_report (report_hash)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:research:v1:hypothesis';

CREATE TABLE IF NOT EXISTS msr_v1_hypothesis_evidence (
    report_hash CHAR(64) NOT NULL,
    hypothesis_key VARCHAR(100) NOT NULL,
    evidence_key VARCHAR(100) NOT NULL,
    PRIMARY KEY (report_hash, hypothesis_key, evidence_key),
    FOREIGN KEY (report_hash, hypothesis_key) REFERENCES msr_v1_hypothesis (report_hash, hypothesis_key),
    FOREIGN KEY (report_hash, evidence_key) REFERENCES msr_v1_evidence (report_hash, evidence_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin COMMENT='market_signal:research:v1:hypothesis_evidence';
