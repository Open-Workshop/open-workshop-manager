-- A duplicate makes the corresponding ALTER fail. No conflicting rows are
-- discarded. Inspect and resolve duplicates before applying this migration.
-- MySQL commits each ALTER separately: if the second fails, the first has
-- already succeeded and must not be repeated without checking the indexes.
ALTER TABLE mods_and_authors
    DROP INDEX ix_mods_and_authors_mod_user,
    ADD UNIQUE INDEX ix_mods_and_authors_mod_user (mod_id, user_id);

ALTER TABLE modpacks_and_authors
    DROP INDEX ix_modpacks_and_authors_modpack_user,
    ADD UNIQUE INDEX ix_modpacks_and_authors_modpack_user (modpack_id, user_id);
