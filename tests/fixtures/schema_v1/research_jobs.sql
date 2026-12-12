CREATE TABLE IF NOT EXISTS msr_v1_analysis_job (
    job_id CHAR(32) PRIMARY KEY,
    request_key CHAR(64) NOT NULL,
    active_key CHAR(64) NULL UNIQUE,
    scope VARCHAR(10) NOT NULL,
    symbol VARCHAR(24) NOT NULL,
    slot VARCHAR(10) NOT NULL,
    request_day DATE NOT NULL,
    model_version VARCHAR(64) NOT NULL,
    status VARCHAR(16) NOT NULL,
    stage VARCHAR(24) NOT NULL,
    progress INT NOT NULL,
    message VARCHAR(500) NOT NULL,
    attempt INT NOT NULL DEFAULT 0,
    max_attempts INT NOT NULL,
    created_at DATETIME(6) NOT NULL,
    updated_at DATETIME(6) NOT NULL,
    started_at DATETIME(6) NULL,
    finished_at DATETIME(6) NULL,
    next_attempt_at DATETIME(6) NOT NULL,
    lease_until DATETIME(6) NULL,
    owner_token CHAR(32) NULL,
    result_key VARCHAR(160) NULL,
    result_revision BIGINT NULL,
    error_code VARCHAR(64) NULL,
    error_message VARCHAR(500) NULL,
    retry_of CHAR(32) NULL,
    INDEX job_ready (status,next_attempt_at),
    INDEX job_request (request_key,created_at),
    INDEX job_symbol (symbol,created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='market_signal:analysis_job:v1';

CREATE TABLE IF NOT EXISTS msr_v1_analysis_worker (
    worker_id CHAR(32) PRIMARY KEY,
    heartbeat_at DATETIME(6) NOT NULL,
    active_jobs INT NOT NULL,
    stop_requested BOOLEAN NOT NULL DEFAULT FALSE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='market_signal:analysis_worker:v1';
