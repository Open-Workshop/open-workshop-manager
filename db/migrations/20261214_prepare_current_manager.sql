-- Apply to the catalog database before deploying the current Manager.
-- Check for duplicate non-NULL usernames before adding the unique index.
-- MySQL commits ALTER TABLE statements separately; inspect existing columns
-- and indexes before retrying a partially applied migration.
ALTER TABLE games
    ADD COLUMN `condition` INT NOT NULL DEFAULT 0,
    ADD COLUMN deletion_retry_at DATETIME NULL,
    ADD INDEX ix_games_deletion_queue (`condition`, deletion_retry_at, id);

ALTER TABLE accounts
    ADD UNIQUE INDEX uq_accounts_username (username);

ALTER TABLE sessions
    ADD INDEX ix_sessions_refresh_broken (refresh_token(72), broken(16));
