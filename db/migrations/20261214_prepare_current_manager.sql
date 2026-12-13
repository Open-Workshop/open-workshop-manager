-- Apply to the catalog database before deploying the current Manager.
-- Check for duplicate non-NULL usernames before adding the unique index.
-- MySQL commits ALTER TABLE statements separately; inspect existing columns
-- and indexes before retrying a partially applied migration.
-- Create new tables before starting multiple Manager workers: SQLAlchemy's
-- create_all check is not atomic across independent worker processes.
CREATE TABLE IF NOT EXISTS mod_event_outbox (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    event_id VARCHAR(32) NOT NULL UNIQUE,
    event_type VARCHAR(32) NOT NULL,
    mod_id INT NOT NULL,
    payload LONGTEXT NOT NULL,
    trace_context TEXT NOT NULL
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS provider_avatar_imports (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    job_id VARCHAR(64) NOT NULL UNIQUE,
    user_id INT NOT NULL,
    source_url VARCHAR(2048) NOT NULL,
    max_bytes BIGINT NOT NULL,
    reset_pending BOOLEAN NOT NULL,
    created_at DATETIME(6) NOT NULL,
    next_attempt_at DATETIME(6) NOT NULL,
    INDEX ix_provider_avatar_imports_next_attempt_at (next_attempt_at),
    INDEX ix_provider_avatar_imports_created_at (created_at),
    FOREIGN KEY (job_id) REFERENCES upload_jobs (id) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS profile_deletions (
    account_id INT NOT NULL PRIMARY KEY,
    avatar_path VARCHAR(512) NULL,
    cleanup_webp BOOLEAN NOT NULL,
    retry_at DATETIME NULL,
    INDEX ix_profile_deletions_retry (retry_at, account_id),
    FOREIGN KEY (account_id) REFERENCES accounts (id)
) ENGINE=InnoDB;

ALTER TABLE games
    ADD COLUMN `condition` INT NOT NULL DEFAULT 0,
    ADD COLUMN deletion_retry_at DATETIME NULL,
    ADD INDEX ix_games_deletion_queue (`condition`, deletion_retry_at, id);

ALTER TABLE accounts
    ADD UNIQUE INDEX uq_accounts_username (username);

ALTER TABLE sessions
    ADD INDEX ix_sessions_refresh_broken (refresh_token(72), broken(16));
