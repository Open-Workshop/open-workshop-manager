-- Rebuild the public profile counter from the catalog. The (mod_id, user_id)
-- key is unique. Run after updating all writers, in a single transaction.
UPDATE accounts AS a
LEFT JOIN (
    SELECT ma.user_id, COUNT(*) AS listed_mods
    FROM mods_and_authors AS ma
    JOIN mods AS m ON m.id = ma.mod_id
    WHERE m.`condition` = 0 AND m.public = 0
    GROUP BY ma.user_id
) AS totals ON totals.user_id = a.id
SET a.author_mods = COALESCE(totals.listed_mods, 0)
WHERE NOT (a.author_mods <=> COALESCE(totals.listed_mods, 0));
