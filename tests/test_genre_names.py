from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, insert
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from tests.test_mod_query_batches import AsyncSessionAdapter
from open_workshop_manager import standarts
from open_workshop_manager.association import api_association_getter
from open_workshop_manager.games import api_genre
from open_workshop_manager.sql_logic import sql_catalog as catalog


@pytest.fixture
def client():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    catalog.Base.metadata.create_all(
        engine,
        tables=[
            catalog.Game.__table__,
            catalog.Genre.__table__,
            catalog.GenreTranslation.__table__,
            catalog.game_genres,
        ],
    )
    app = FastAPI()
    standarts.install_exception_handlers(app)
    app.include_router(api_genre.router)
    app.include_router(api_association_getter.router)

    class TestSession(AsyncSessionAdapter):
        async def __aexit__(self, *_args):
            self.session.close()

    def start():
        return TestSession(Session(engine, expire_on_commit=False))

    with (
        TestClient(app) as http,
        patch.object(api_genre, "_ensure_genre_crud_access"),
        patch.object(catalog, "AsyncSessionLocal", side_effect=start),
    ):
        yield http, engine
    engine.dispose()


def test_localized_genre_read_search_and_patch(client):
    http, engine = client
    creation = {
        "name": "sandbox",
        "language": "en",
        "translations": {"zh": "沙盒", "ru": "Песочница"},
    }
    created = http.post("/genres", json=creation)
    assert created.status_code == 201
    genre = created.json()
    path = created.headers["Location"]
    zh = {"X-Tag-Language": "zh"}
    translated = dict(genre, name="沙盒", original_name="sandbox")
    assert http.get(path, headers=zh).json() == translated
    assert http.get(path).json() == genre
    for term in ("ПЕСОЧ", "盒", "SanD"):
        response = http.get("/genres", params={"name": term}, headers=zh)
        assert response.json()["items"] == [translated]
        assert response.json()["pagination"]["total"] == 1
        assert "x-tag-language" in response.headers["Vary"].lower()
    assert http.get("/genres", params={"name": "%"}).json()["items"] == []
    with engine.begin() as conn:
        conn.execute(
            insert(catalog.Game),
            [
                dict(
                    id=i,
                    name=str(i),
                    type="game",
                    mods_count=0,
                    mods_downloads=0,
                    source="local",
                )
                for i in (1, 2)
            ],
        )
        conn.execute(
            insert(catalog.game_genres),
            [dict(game_id=i, genre_id=genre["id"]) for i in (1, 2)],
        )
    assert http.get("/games/1/genres", headers=zh).json()["items"] == [translated]
    mapped = http.get("/games/genres?game_ids=1&game_ids=2&only_ids=false", headers=zh)
    assert mapped.json()["items_by_game_id"] == {"1": [translated], "2": [translated]}
    assert http.patch(path, json={"translations": {"zh": None}}).status_code == 200
    assert http.get(path, headers=zh).json()["name"] == "sandbox"
    assert http.get("/genres", params={"name": "盒"}).json()["items"] == []
    assert (
        http.get(path, headers={"X-Tag-Language": "ru"}).json()["name"] == "Песочница"
    )
    assert http.delete(path).status_code == 204
    assert http.post("/genres", json=creation).status_code == 201


def test_genre_conflicts_are_checked_at_write_time(client):
    http, _ = client
    assert http.post("/genres", json={"name": "action"}).is_error
    en = {"name": "action", "language": "en", "translations": {"ru": "Экшен"}}
    assert http.post("/genres", json=en).status_code == 201
    for lang in ("all", "ru"):
        response = http.post("/genres", json={"language": lang, "name": " ЭКШЕН "})
        assert response.status_code == 409
    assert (
        http.post("/genres", json={"name": "RPG", "language": "all"}).status_code == 201
    )
    assert (
        http.patch("/genres/1", json={"translations": {"zh": "rpg"}}).status_code == 409
    )
    assert http.get("/genres/1").json()["translations"] == {"ru": "Экшен"}
    assert (
        http.post("/genres", json={"name": "action", "language": "ru"}).status_code
        == 201
    )
    assert len(http.get("/genres", params={"name": "action"}).json()["items"]) == 2
