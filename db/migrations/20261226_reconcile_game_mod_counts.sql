-- Published inventory includes all visibility levels (condition = 0).
-- Serialize this one-time reconciliation with mod publication, moves and deletion.
LOCK TABLES games AS g WRITE, mods READ;
UPDATE games AS g
LEFT JOIN (
    SELECT game, COUNT(*) AS published_mods
    FROM mods
    WHERE `condition` = 0 AND game IS NOT NULL
    GROUP BY game
) AS totals ON totals.game = g.id
SET g.mods_count = COALESCE(totals.published_mods, 0)
WHERE NOT (g.mods_count <=> COALESCE(totals.published_mods, 0));
UNLOCK TABLES;
