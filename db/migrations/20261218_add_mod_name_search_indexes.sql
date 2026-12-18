-- Cover substring search and download ordering, with or without a game filter.
-- The wider global index replaces its narrower prefix to prevent the optimizer
-- from choosing that non-covering index for name searches.
ALTER TABLE mods
    ADD INDEX ix_mods_name_search (`condition`, public, downloads, id, game, adult, name),
    ADD INDEX ix_mods_game_name_search (`condition`, public, game, downloads, id, adult, name),
    DROP INDEX ix_mods_feed_downloads,
    ALGORITHM=INPLACE, LOCK=NONE;
