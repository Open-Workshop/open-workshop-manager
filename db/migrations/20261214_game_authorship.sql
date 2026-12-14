-- Existing games intentionally remain ownerless until assigned by an administrator.
ALTER TABLE accounts
    ADD COLUMN publish_games BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN change_self_games BOOLEAN NOT NULL DEFAULT TRUE,
    ADD COLUMN change_games BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN change_authorship_games BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN delete_games BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE games_and_authors (
    game_id INT NOT NULL,
    user_id INT NOT NULL,
    owner BOOLEAN NOT NULL,
    UNIQUE KEY ix_games_and_authors_game_user (game_id, user_id),
    KEY ix_games_and_authors_user_game (user_id, game_id),
    CONSTRAINT fk_games_and_authors_account FOREIGN KEY (user_id) REFERENCES accounts(id)
);
