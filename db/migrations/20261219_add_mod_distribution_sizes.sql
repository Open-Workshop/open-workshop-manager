-- Run against catalog. Existing uploads can continue until the coordinated cutover.
-- Backfill these nullable columns from current Storage manifests and layout metadata.
ALTER TABLE mods
    ADD COLUMN size_direct BIGINT NULL,
    ADD COLUMN size_torrent BIGINT NULL,
    ALGORITHM=INSTANT;

-- After backfill, while Manager/Loader are quiescent, rebuild the covering
-- index and remove the obsolete original-ZIP size column.
-- Execute this phase only after confirming complete coverage of stored archives.
-- ALTER TABLE mods
--     DROP INDEX ix_mods_feed_bounds,
--     ADD INDEX ix_mods_feed_bounds (`condition`, public, game, size_direct, size_torrent, size_unpacked),
--     DROP COLUMN size,
--     ALGORITHM=INPLACE, LOCK=NONE;
