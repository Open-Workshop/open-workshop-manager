-- Requires every existing modpack to reference a game.
ALTER TABLE `modpacks` MODIFY COLUMN `game` INT NOT NULL;
