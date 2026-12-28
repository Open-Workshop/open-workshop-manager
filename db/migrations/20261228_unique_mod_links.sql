-- MySQL 8. Run in a fresh mysql session without --force, after backing up
-- both tables. On error disconnect immediately. See migration_scripts/README.md.
SET SESSION lock_wait_timeout = 15;
SET SESSION innodb_lock_wait_timeout = 15;
SET SESSION sql_mode = 'STRICT_ALL_TABLES,NO_ENGINE_SUBSTITUTION,ONLY_FULL_GROUP_BY';

CREATE TEMPORARY TABLE ow_dep_counts (
    mod_id INT NOT NULL,
    dependence INT NOT NULL,
    optional TINYINT NOT NULL CHECK (optional IN (0, 1)),
    copies BIGINT NOT NULL,
    PRIMARY KEY (mod_id, dependence)
) ENGINE=InnoDB;
CREATE TEMPORARY TABLE ow_conflict_counts (
    mod_id INT NOT NULL,
    conflict INT NOT NULL,
    copies BIGINT NOT NULL,
    PRIMARY KEY (mod_id, conflict)
) ENGINE=InnoDB;

SET autocommit = 0;
LOCK TABLES unity_mods_dependencies WRITE, unity_mods_conflicts WRITE;

-- Group by all fields. Two values of optional for the same pair collide
-- on the temporary key BEFORE any changes to the catalog.
INSERT INTO ow_dep_counts
    SELECT mod_id, dependence, optional, COUNT(*)
    FROM unity_mods_dependencies GROUP BY mod_id, dependence, optional;
INSERT INTO ow_conflict_counts
    SELECT mod_id, conflict, COUNT(*)
    FROM unity_mods_conflicts GROUP BY mod_id, conflict;

-- The original tables have no row ID. Replace only repeated pairs.
DELETE unity_mods_dependencies FROM unity_mods_dependencies
    JOIN ow_dep_counts USING (mod_id, dependence) WHERE copies > 1;
INSERT INTO unity_mods_dependencies (mod_id, dependence, optional)
    SELECT mod_id, dependence, optional FROM ow_dep_counts WHERE copies > 1;
DELETE unity_mods_conflicts FROM unity_mods_conflicts
    JOIN ow_conflict_counts USING (mod_id, conflict) WHERE copies > 1;
INSERT INTO unity_mods_conflicts (mod_id, conflict)
    SELECT mod_id, conflict FROM ow_conflict_counts WHERE copies > 1;
COMMIT;

ALTER TABLE unity_mods_dependencies
    MODIFY mod_id INT NOT NULL,
    MODIFY dependence INT NOT NULL,
    DROP INDEX ix_unity_mods_dependencies_mod_dependence,
    ADD UNIQUE INDEX ix_unity_mods_dependencies_mod_dependence (mod_id, dependence);
ALTER TABLE unity_mods_conflicts
    DROP INDEX ix_unity_mods_conflicts_mod_conflict,
    ADD UNIQUE INDEX ix_unity_mods_conflicts_mod_conflict (mod_id, conflict);

UNLOCK TABLES;
SET autocommit = 1;
DROP TEMPORARY TABLE ow_dep_counts, ow_conflict_counts;
