from __future__ import annotations

import asyncio
import datetime
from contextlib import asynccontextmanager
import pathlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import Delete, Insert, Update


ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

if "aiomysql" not in sys.modules:
    aiomysql_stub = types.ModuleType("aiomysql")
    aiomysql_stub.__version__ = "0"
    aiomysql_stub.paramstyle = "pyformat"
    aiomysql_stub.connect = lambda *args, **kwargs: None  # pragma: no cover
    aiomysql_stub.Warning = type("Warning", (Exception,), {})
    aiomysql_stub.Error = type("Error", (Exception,), {})
    aiomysql_stub.InterfaceError = type("InterfaceError", (Exception,), {})
    aiomysql_stub.DataError = type("DataError", (Exception,), {})
    aiomysql_stub.DatabaseError = type("DatabaseError", (Exception,), {})
    aiomysql_stub.OperationalError = type("OperationalError", (Exception,), {})
    aiomysql_stub.IntegrityError = type("IntegrityError", (Exception,), {})
    aiomysql_stub.ProgrammingError = type("ProgrammingError", (Exception,), {})
    aiomysql_stub.InternalError = type("InternalError", (Exception,), {})
    aiomysql_stub.NotSupportedError = type("NotSupportedError", (Exception,), {})
    aiomysql_stub.Cursor = type("Cursor", (), {})
    aiomysql_stub.SSCursor = type("SSCursor", (), {})
    aiomysql_cursors_stub = types.ModuleType("aiomysql.cursors")
    aiomysql_cursors_stub.SSCursor = aiomysql_stub.SSCursor
    sys.modules["aiomysql.cursors"] = aiomysql_cursors_stub
    sys.modules["aiomysql"] = aiomysql_stub


from open_workshop_manager import standarts
from open_workshop_manager.api_models import UploadRead
from open_workshop_manager import main as app_main
from open_workshop_manager.mods import api_mod
from open_workshop_manager.social import api_profile
from open_workshop_manager.social import api_session
from open_workshop_manager.sql_logic import sql_account, sql_catalog
from open_workshop_manager.uploads import api_uploads


class _DummyResult:
    def __init__(self, first_value: object | None = None) -> None:
        self._first_value = first_value

    def first(self) -> object | None:
        return self._first_value

    def scalar_one_or_none(self) -> object | None:
        return self._first_value

    def scalars(self) -> "_DummyResult":
        return self

    def all(self) -> list[object]:
        if self._first_value is None:
            return []
        if isinstance(self._first_value, list):
            return self._first_value
        return [self._first_value]


class _MutableSession:
    def __init__(
        self,
        *,
        scalar_values: list[object | None] | None = None,
        execute_first_values: list[object | None] | None = None,
        get_map: dict[type, object] | None = None,
        next_id: int = 1,
    ) -> None:
        self.scalar_values = list(scalar_values or [])
        self.execute_first_values = list(execute_first_values or [])
        self.get_map = dict(get_map or {})
        self.next_id = next_id
        self.added: list[object] = []
        self.execute_statements: list[object] = []
        self.commit_count = 0
        self.flush_count = 0

    async def __aenter__(self) -> "_MutableSession":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    @asynccontextmanager
    async def begin_nested(self):
        yield self

    async def scalar(self, stmt) -> object | None:
        if self.scalar_values:
            return self.scalar_values.pop(0)
        return None

    def _resolve_target(self, entity: type, ident: object | None) -> object | None:
        target = self.get_map.get(entity)
        if isinstance(target, dict):
            if ident is None:
                return None
            try:
                ident_value = int(ident)
            except (TypeError, ValueError):
                return None
            return target.get(ident_value)
        if target is None:
            return None
        if ident is None:
            return target
        return target if getattr(target, "id", None) == ident else None

    def _apply_update(self, stmt: Update) -> None:
        table_name = stmt.table.name
        params = stmt.compile().params

        if table_name == sql_catalog.Game.__tablename__:
            game_targets = self.get_map.get(sql_catalog.Game)
            target_id = None
            for key, value in params.items():
                if key.startswith("id_"):
                    try:
                        target_id = int(value)
                    except (TypeError, ValueError):
                        target_id = None
                    break
            if isinstance(game_targets, dict):
                game = self._resolve_target(sql_catalog.Game, target_id)
                if game is None and len(game_targets) == 1:
                    game = next(iter(game_targets.values()))
            else:
                game = game_targets

            if game is None:
                return

            try:
                sql_text = str(stmt.compile(compile_kwargs={"literal_binds": True}))
            except Exception:  # pragma: no cover - fallback for unusual SQLAlchemy paths
                sql_text = str(stmt)

            if "mods_count" in sql_text:
                current = int(getattr(game, "mods_count", 0) or 0)
                if "+ 1" in sql_text or "+1" in sql_text:
                    game.mods_count = current + 1
                elif "- 1" in sql_text or "-1" in sql_text:
                    game.mods_count = current - 1
                else:
                    new_value = params.get("mods_count")
                    if new_value is not None:
                        game.mods_count = int(new_value)
            return

        if table_name == sql_catalog.Mod.__tablename__:
            target = self._resolve_target(sql_catalog.Mod, None)
        elif table_name == sql_catalog.Resource.__tablename__:
            target = self._resolve_target(sql_catalog.Resource, None)
        elif table_name == sql_account.Account.__tablename__:
            target = self._resolve_target(sql_account.Account, None)
        elif table_name == sql_account.Session.__tablename__:
            target = self._resolve_target(sql_account.Session, None)
        else:
            target = None

        if target is None:
            return

        for key, value in params.items():
            if key.startswith("id_"):
                continue
            if hasattr(target, key):
                setattr(target, key, value)

    async def execute(self, stmt) -> _DummyResult:
        self.execute_statements.append(stmt)
        if isinstance(stmt, Update):
            self._apply_update(stmt)
        elif isinstance(stmt, Delete):
            pass
        first_value = self.execute_first_values.pop(0) if self.execute_first_values else None
        return _DummyResult(first_value)

    async def get(self, entity, ident, **kwargs) -> object | None:
        return self._resolve_target(entity, ident)

    def add(self, obj) -> None:
        self.added.append(obj)
        self.get_map[type(obj)] = obj

    async def flush(self) -> None:
        self.flush_count += 1
        if not self.added:
            return
        obj = self.added[-1]
        if getattr(obj, "id", None) is None:
            setattr(obj, "id", self.next_id)
            self.next_id += 1

    async def commit(self) -> None:
        self.commit_count += 1


class _DummyAiohttpResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        json_payload: object | None = None,
        read_payload: bytes = b"",
    ) -> None:
        self.status = status
        self.content = self
        self._json_payload = json_payload
        self._read_payload = read_payload

    async def __aenter__(self) -> "_DummyAiohttpResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def json(self) -> object:
        return self._json_payload

    async def read(self) -> bytes:
        return self._read_payload

    async def iter_chunked(self, size):
        for offset in range(0, len(self._read_payload), size):
            yield self._read_payload[offset:offset + size]


class _DummyAiohttpSession:
    def __init__(self, token_payload: object, userinfo_payload: object, picture_payload: bytes) -> None:
        self.calls: list[tuple[str, str, object | None]] = []
        self._token_response = _DummyAiohttpResponse(status=200, json_payload=token_payload)
        self._userinfo_response = _DummyAiohttpResponse(status=200, json_payload=userinfo_payload)
        self._picture_response = _DummyAiohttpResponse(status=200, read_payload=picture_payload)

    async def __aenter__(self) -> "_DummyAiohttpSession":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    def post(self, url: str, data=None) -> _DummyAiohttpResponse:
        self.calls.append(("POST", url, data))
        return self._token_response

    def get(self, url: str, headers=None) -> _DummyAiohttpResponse:
        self.calls.append(("GET", url, headers))
        if "userinfo" in url:
            return self._userinfo_response
        return self._picture_response


class OAuthBlockExpiryTests(unittest.TestCase):
    def test_expired_blocks_do_not_prevent_registration_or_linking(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        table = sql_account.blocked_account_creation
        table.create(engine)
        now = datetime.datetime(2026, 12, 12, 12)
        try:
            with Session(engine) as session:
                session.execute(insert(table), [
                    {"google_id": "expired", "yandex_id": 1, "forget": now - datetime.timedelta(seconds=1)},
                    {"google_id": "boundary", "yandex_id": 2, "forget": now},
                    {"google_id": "active", "yandex_id": 3, "forget": now + datetime.timedelta(seconds=1)},
                    {"google_id": "missing-expiry", "yandex_id": 4, "forget": None},
                    {"google_id": "mixed", "yandex_id": 5, "forget": now - datetime.timedelta(days=1)},
                    {"google_id": "mixed", "yandex_id": 5, "forget": now + datetime.timedelta(days=1)},
                ])
                session.commit()

                class Adapter:
                    async def execute(self, statement):
                        return session.execute(statement)

                for column, ids in (
                    (table.c.google_id, ["expired", "boundary", "active", "missing-expiry", "mixed", "absent"]),
                    (table.c.yandex_id, [1, 2, 3, 4, 5, 6]),
                ):
                    with self.subTest(provider=column.name):
                        outcomes = [asyncio.run(api_session._provider_registration_blocked(
                            Adapter(), column, provider_id, now
                        )) for provider_id in ids]
                        self.assertEqual(outcomes, [False, False, True, True, True, False])
        finally:
            engine.dispose()


class OAuthRefreshUploadTests(unittest.TestCase):
    def test_provider_avatar_limit_must_be_explicit_and_positive(self) -> None:
        with patch.object(api_session.config, "_LEGACY_CONFIG", None):
            for value in ("", "0", "-1", "not-a-number"):
                with self.subTest(value=value), patch.dict("os.environ", {"PROVIDER_AVATAR_MAX_BYTES": value}):
                    with self.assertRaises(ValueError):
                        api_session.config.provider_avatar_max_bytes()
            with patch.dict("os.environ", {"PROVIDER_AVATAR_MAX_BYTES": "4096"}):
                self.assertEqual(api_session.config.provider_avatar_max_bytes(), 4096)

    @classmethod
    def setUpClass(cls) -> None:
        app = FastAPI()
        standarts.install_exception_handlers(app)
        app.include_router(api_profile.router)
        app.include_router(api_mod.router)
        app.include_router(api_session.router)
        app.include_router(api_uploads.router)
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()

    def setUp(self) -> None:
        self.client.cookies.clear()
        api_uploads.UPLOAD_JOBS.clear()
        retry_patch = patch.object(api_uploads.config, "storage_callback_retry_seconds", return_value=2)
        retry_patch.start()
        self.addCleanup(retry_patch.stop)

    def test_session_pairs_use_distinct_url_safe_tokens_and_keep_lifetimes(self) -> None:
        now = datetime.datetime(2026, 5, 1, 12, 0)
        tokens = set()
        for _ in range(32):
            access, refresh, access_end, refresh_end = sql_account.generate_session_pair(now)
            self.assertRegex(access, r"^[A-Za-z0-9_-]{43}$")
            self.assertRegex(refresh, r"^[A-Za-z0-9_-]{43}$")
            self.assertNotEqual(access, refresh)
            self.assertNotIn(access, tokens)
            self.assertNotIn(refresh, tokens)
            tokens.update((access, refresh))
            self.assertEqual(access_end, now + datetime.timedelta(minutes=40))
            self.assertEqual(refresh_end, now + datetime.timedelta(days=60))

    def test_refresh_session_rotates_tokens_and_sets_cookies(self) -> None:
        session_row = SimpleNamespace(
            id=1,
            owner_id=42,
            access_token=sql_account.hash_session_token("old-access"),
            refresh_token=sql_account.hash_session_token("old-refresh"),
            broken=None,
            login_method="password",
            last_request_date=None,
            end_date_access=datetime.datetime(2026, 4, 27, 12, 40, 0),
            end_date_refresh=datetime.datetime.now() + datetime.timedelta(days=1),
        )
        account_row = SimpleNamespace(id=42)
        session = _MutableSession(
            execute_first_values=[session_row.id],
            get_map={sql_account.Account: account_row, sql_account.Session: session_row},
        )

        with patch.object(api_session.account, "AsyncSessionLocal", return_value=session), patch.object(
            api_session.account.secrets,
            "token_urlsafe",
            side_effect=["new-access-token", "new-refresh-token"],
        ):
            response = self.client.post(
                "/sessions/current/refresh",
                cookies={
                    "accessToken": "old-access",
                    "refreshToken": "old-refresh",
                },
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("access_expires_at", body)
        self.assertIn("refresh_expires_at", body)
        self.assertEqual(session_row.access_token, sql_account.hash_session_token("new-access-token"))
        self.assertEqual(session_row.refresh_token, sql_account.hash_session_token("new-refresh-token"))
        self.assertEqual(session_row.owner_id, 42)
        self.assertEqual(session.commit_count, 1)
        self.assertEqual(response.cookies.get("accessToken"), "new-access-token")
        self.assertEqual(response.cookies.get("refreshToken"), "new-refresh-token")

    def test_google_oauth_callback_creates_account_and_uploads_avatar(self) -> None:
        new_account = SimpleNamespace(
            id=None,
            google_id=None,
            username="",
            avatar_url="",
            comments=0,
            author_mods=0,
            registration_date=None,
            reputation=0,
        )
        session = _MutableSession(next_id=123)

        dummy_aiohttp = _DummyAiohttpSession(
            token_payload={"access_token": "google-access"},
            userinfo_payload={
                "id": "google-user-id",
                "picture": "https://lh3.googleusercontent.com/avatar.png",
            },
            picture_payload=b"avatar-bytes",
        )

        with patch.object(
            api_session,
            "_google_token_data",
            return_value={
                "client_id": "client-id",
                "client_secret": "client-secret",
                "redirect_uri": "https://example.com/oauth/google/callback",
                "grant_type": "authorization_code",
            },
        ), patch.object(api_session.account, "check_access", AsyncMock(return_value=False)), patch.object(
            api_session.account,
            "AsyncSessionLocal",
            return_value=session,
        ), patch.object(
            api_session.account.secrets,
            "token_urlsafe",
            side_effect=["google-access-token", "google-refresh-token"],
        ), patch.object(
            api_session.aiohttp,
            "ClientSession",
            return_value=dummy_aiohttp,
        ), patch.object(api_session, "_queue_provider_avatar", AsyncMock(return_value=True)) as queued:
            response = self.client.get(
                "/oauth/google/callback",
                params={"code": "auth-code", "state": "state-123"},
                cookies={
                    api_session.GOOGLE_OAUTH_STATE_COOKIE: "state-123",
                    api_session.GOOGLE_OAUTH_CODE_VERIFIER_COOKIE: "code-verifier-123",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("закрыть его сами", response.text)
        self.assertEqual(session.commit_count, 1)
        self.assertEqual(len(session.added), 1)
        self.assertEqual(session.added[0].google_id, "google-user-id")
        self.assertNotEqual(getattr(session.added[0], "avatar_url", None), "local.webp")
        queued.assert_awaited_once_with("https://lh3.googleusercontent.com/avatar.png", 123)
        self.assertEqual(response.cookies.get("accessToken"), "google-access-token")
        self.assertEqual(response.cookies.get("refreshToken"), "google-refresh-token")
        self.assertRegex(response.cookies.get(api_session.AUTH_ANALYTICS_COOKIE, ""), r"^login\.google\.123\.[a-f0-9]{16}$")
        self.assertEqual(
            [call[0] for call in dummy_aiohttp.calls],
            ["POST", "GET"],
        )

    def test_google_provider_avatar_is_not_published_before_loader_callback(
        self,
    ) -> None:
        session = _MutableSession(next_id=123)
        dummy_aiohttp = _DummyAiohttpSession(
            token_payload={"access_token": "google-access"},
            userinfo_payload={
                "id": "google-user-id",
                "picture": "https://lh3.googleusercontent.com/avatar.png",
            },
            picture_payload=b"avatar-bytes",
        )
        queued = AsyncMock(return_value=True)
        with (
            patch.object(
                api_session,
                "_google_token_data",
                return_value={
                    "client_id": "client-id",
                    "client_secret": "client-secret",
                    "redirect_uri": "https://example.com/oauth/google/callback",
                    "grant_type": "authorization_code",
                },
            ),
            patch.object(
                api_session.account, "check_access", AsyncMock(return_value=False)
            ),
            patch.object(
                api_session.account, "AsyncSessionLocal", return_value=session
            ),
            patch.object(
                api_session.account.secrets,
                "token_urlsafe",
                side_effect=["google-access-token", "google-refresh-token"],
            ),
            patch.object(
                api_session.aiohttp, "ClientSession", return_value=dummy_aiohttp
            ),
            patch.object(api_session, "_queue_provider_avatar", queued),
        ):
            response = self.client.get(
                "/oauth/google/callback",
                params={"code": "auth-code", "state": "state-123"},
                cookies={
                    api_session.GOOGLE_OAUTH_STATE_COOKIE: "state-123",
                    api_session.GOOGLE_OAUTH_CODE_VERIFIER_COOKIE: "code-verifier-123",
                },
            )
        self.assertEqual(response.status_code, 200)
        queued.assert_awaited_once_with("https://lh3.googleusercontent.com/avatar.png", 123)
        self.assertNotEqual(getattr(session.added[0], "avatar_url", None), "local.webp")

    def test_yandex_oauth_authorize_sets_state_cookie(self) -> None:
        with (
            patch.object(
                api_session.secrets,
                "token_urlsafe",
                return_value="state-123",
            ),
            patch.object(
                api_session.yandex_oauth,
                "get_authorization_url",
                return_value="https://oauth.yandex.test/authorize?state=state-123",
            ) as auth_url_mock,
        ):
            response = self.client.get("/oauth/yandex/authorize", follow_redirects=False)

        self.assertEqual(response.status_code, 307)
        self.assertEqual(
            response.headers["location"],
            "https://oauth.yandex.test/authorize?state=state-123",
        )
        self.assertEqual(
            response.cookies.get(api_session.YANDEX_OAUTH_STATE_COOKIE),
            "state-123",
        )
        auth_url_mock.assert_called_once_with(state="state-123")

    def test_yandex_oauth_callback_links_existing_account(self) -> None:
        linked_account = SimpleNamespace(
            id=42,
            yandex_id=None,
            google_id=None,
            username="linked",
            avatar_url="",
            comments=0,
            author_mods=0,
            registration_date=None,
            reputation=0,
        )
        session = _MutableSession(
            scalar_values=[None, linked_account],
            get_map={sql_account.Account: linked_account},
        )

        class _DummyYandexUser:
            id = 777
            login = "yandex-login"
            is_avatar_empty = True
            default_avatar_id = None

        class _DummyYandexID:
            def __init__(self, oauth_token: str) -> None:
                self.oauth_token = oauth_token

            async def get_user_info_json(self, with_openid_identity: bool = False):
                return _DummyYandexUser()

        with patch.object(
            api_session.yandex_oauth,
            "get_token_from_code",
            AsyncMock(return_value=SimpleNamespace(access_token="yandex-access")),
        ), patch.object(api_session, "AsyncYandexID", _DummyYandexID), patch.object(
            api_session.account,
            "check_access",
            AsyncMock(return_value={"owner_id": 42, "authenticated": True}),
        ), patch.object(
            api_session.account,
            "AsyncSessionLocal",
            return_value=session,
        ), patch.object(
            api_session.account.secrets,
            "token_urlsafe",
            side_effect=["yandex-access-token", "yandex-refresh-token"],
        ):
            response = self.client.get(
                "/oauth/yandex/callback",
                params={"code": "auth-code", "cid": "device123", "state": "state-123"},
                cookies={api_session.YANDEX_OAUTH_STATE_COOKIE: "state-123"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("закрыть его сами", response.text)
        self.assertEqual(linked_account.yandex_id, 777)
        self.assertEqual(session.commit_count, 1)
        self.assertEqual(response.cookies.get("accessToken"), "yandex-access-token")
        self.assertEqual(response.cookies.get("refreshToken"), "yandex-refresh-token")
        self.assertRegex(response.cookies.get(api_session.AUTH_ANALYTICS_COOKIE, ""), r"^linked\.yandex\.42\.[a-f0-9]{16}$")

    def test_yandex_oauth_callback_rejects_state_mismatch(self) -> None:
        token_mock = AsyncMock(side_effect=AssertionError("token exchange must not happen"))
        with patch.object(
            api_session.yandex_oauth,
            "get_token_from_code",
            token_mock,
        ):
            response = self.client.get(
                "/oauth/yandex/callback",
                params={"code": "auth-code", "state": "callback-state"},
                cookies={api_session.YANDEX_OAUTH_STATE_COOKIE: "cookie-state"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertNotIn(api_session.AUTH_ANALYTICS_COOKIE, response.cookies)
        self.assertIn("Yandex OAuth state mismatch", response.text)
        token_mock.assert_not_awaited()

    def test_resource_image_create_uses_game_screenshot_access_for_games(self) -> None:
        resource = SimpleNamespace(
            id=None,
            type="screenshot",
            url="",
            size=None,
            date_event=None,
            sort_order=0,
            owner_type="games",
            owner_id=7,
        )
        session = _MutableSession(next_id=555, get_map={sql_catalog.Game: SimpleNamespace(id=7, condition=0)})

        access_game_action = AsyncMock(
            return_value=SimpleNamespace(
                authenticated=True,
                owner_id=42,
                edit=SimpleNamespace(
                    screenshots=SimpleNamespace(value=True, reason="", reason_code="")
                ),
            )
        )
        access_mods = AsyncMock(side_effect=AssertionError("access_mods must not be called"))
        captured_payload: dict[str, object] = {}

        def fake_create_transfer_jwt(payload, audience, ttl_seconds, issuer="manager"):
            captured_payload.update(payload)
            captured_payload["audience"] = audience
            captured_payload["ttl_seconds"] = ttl_seconds
            captured_payload["issuer"] = issuer
            return "upload-token"

        with patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", "secret", create=True), patch.object(
            api_uploads.tools,
            "access_game_action",
            access_game_action,
        ), patch.object(
            api_uploads.tools,
            "access_mods",
            access_mods,
        ), patch.object(
            api_uploads.tools,
            "create_transfer_jwt",
            side_effect=fake_create_transfer_jwt,
        ), patch.object(
            api_uploads.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.post(
                "/uploads",
                json={
                    "kind": "resource_image",
                    "owner_type": "resource",
                    "mode": "create",
                    "resource_owner_type": "games",
                    "resource_owner_id": 7,
                    "resource_type": "screenshot",
                    "resource_sort_order": 17,
                },
            )

        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["kind"], "resource_image")
        self.assertEqual(body["owner_id"], 7)
        self.assertEqual(body["resource_id"], 555)
        self.assertEqual(session.commit_count, 1)
        self.assertEqual(session.flush_count, 1)
        self.assertEqual(len(session.added), 2)
        resource_row = next(obj for obj in session.added if isinstance(obj, sql_catalog.Resource))
        self.assertEqual(resource_row.sort_order, 17)
        self.assertTrue(any(isinstance(obj, sql_catalog.Resource) for obj in session.added))
        self.assertTrue(any(isinstance(obj, sql_catalog.UploadJob) for obj in session.added))
        self.assertEqual(captured_payload["transfer_kind"], "img")
        self.assertEqual(captured_payload["storage_type"], "resource")
        self.assertEqual(captured_payload["file_kind"], "img")
        self.assertEqual(captured_payload["callback_action"], "resource_add")
        self.assertEqual(captured_payload["resource_sort_order"], 17)
        self.assertEqual(captured_payload["target_path"], "games/7/555.webp")
        access_game_action.assert_awaited_once_with(request=ANY, game_id=7)
        access_mods.assert_not_awaited()

    def test_resource_image_create_uses_modpack_access_for_modpacks(self) -> None:
        resource = SimpleNamespace(
            id=None,
            type="screenshot",
            url="",
            size=None,
            date_event=None,
            sort_order=0,
            owner_type="modpacks",
            owner_id=7,
        )
        session = _MutableSession(next_id=555)

        access_modpacks = AsyncMock(return_value=True)
        access_game_action = AsyncMock(side_effect=AssertionError("access_game_action must not be called"))
        access_mods = AsyncMock(side_effect=AssertionError("access_mods must not be called"))
        captured_payload: dict[str, object] = {}

        def fake_create_transfer_jwt(payload, audience, ttl_seconds, issuer="manager"):
            captured_payload.update(payload)
            captured_payload["audience"] = audience
            captured_payload["ttl_seconds"] = ttl_seconds
            captured_payload["issuer"] = issuer
            return "upload-token"

        with patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", "secret", create=True), patch.object(
            api_uploads.tools,
            "access_game_action",
            access_game_action,
        ), patch.object(
            api_uploads.tools,
            "access_mods",
            access_mods,
        ), patch.object(
            api_uploads.tools,
            "access_modpacks",
            access_modpacks,
        ), patch.object(
            api_uploads.tools,
            "create_transfer_jwt",
            side_effect=fake_create_transfer_jwt,
        ), patch.object(
            api_uploads.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.post(
                "/uploads",
                json={
                    "kind": "resource_image",
                    "owner_type": "resource",
                    "mode": "create",
                    "resource_owner_type": "modpacks",
                    "resource_owner_id": 7,
                    "resource_type": "screenshot",
                    "resource_sort_order": 17,
                },
            )

        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["kind"], "resource_image")
        self.assertEqual(body["owner_id"], 7)
        self.assertEqual(body["resource_id"], 555)
        self.assertEqual(session.commit_count, 1)
        self.assertEqual(session.flush_count, 1)
        self.assertEqual(len(session.added), 2)
        resource_row = next(obj for obj in session.added if isinstance(obj, sql_catalog.Resource))
        self.assertEqual(resource_row.sort_order, 17)
        self.assertTrue(any(isinstance(obj, sql_catalog.Resource) for obj in session.added))
        self.assertTrue(any(isinstance(obj, sql_catalog.UploadJob) for obj in session.added))
        self.assertEqual(captured_payload["transfer_kind"], "img")
        self.assertEqual(captured_payload["storage_type"], "resource")
        self.assertEqual(captured_payload["file_kind"], "img")
        self.assertEqual(captured_payload["callback_action"], "resource_add")
        self.assertEqual(captured_payload["resource_sort_order"], 17)
        self.assertEqual(captured_payload["target_path"], "modpacks/7/555.webp")
        access_modpacks.assert_awaited_once()
        access_game_action.assert_not_awaited()
        access_mods.assert_not_awaited()

    def test_profile_avatar_create_uses_avatar_file_kind(self) -> None:
        session = _MutableSession(
            next_id=777,
            get_map={sql_account.Account: SimpleNamespace(id=7, username="active")},
        )
        access_profile = AsyncMock(
            return_value=SimpleNamespace(
                authenticated=True,
                edit=SimpleNamespace(
                    avatar=SimpleNamespace(value=True, reason="", reason_code=""),
                ),
            )
        )
        captured_payload: dict[str, object] = {}

        def fake_create_transfer_jwt(payload, audience, ttl_seconds, issuer="manager"):
            captured_payload.update(payload)
            captured_payload["audience"] = audience
            captured_payload["ttl_seconds"] = ttl_seconds
            captured_payload["issuer"] = issuer
            return "upload-token"

        with patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", "secret", create=True), patch.object(
            api_uploads.tools,
            "access_profile",
            access_profile,
        ), patch.object(
            api_uploads.tools,
            "create_transfer_jwt",
            side_effect=fake_create_transfer_jwt,
        ), patch.object(
            api_uploads.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.post(
                "/uploads",
                json={
                    "kind": "profile_avatar",
                    "owner_type": "profile",
                    "owner_id": 7,
                    "mode": "create",
                },
            )

        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["kind"], "profile_avatar")
        self.assertEqual(body["owner_id"], 7)
        self.assertEqual(body["mode"], "create")
        self.assertEqual(session.commit_count, 1)
        self.assertEqual(len(session.added), 1)
        self.assertTrue(any(isinstance(obj, sql_catalog.UploadJob) for obj in session.added))
        self.assertEqual(captured_payload["transfer_kind"], "img")
        self.assertEqual(captured_payload["storage_type"], "avatar")
        self.assertEqual(captured_payload["file_kind"], "img")
        self.assertEqual(captured_payload["callback_action"], "avatar_set")
        self.assertEqual(captured_payload["target_path"], "7.webp")
        access_profile.assert_awaited_once()

    def test_mod_archive_format_is_signed_for_creation_and_replacement(self) -> None:
        for mode, condition in (("create", 1), ("replace", 0)):
            for fmt in ("zip", "7z", "rar", "tar", "tar.gz", "tar.xz", "tar.zst"):
                mod = SimpleNamespace(id=7, condition=condition, source="local",
                                      source_id=None, game=None, public=0)
                session = _MutableSession(get_map={sql_catalog.Mod: mod})
                with (
                    self.subTest(mode=mode, fmt=fmt),
                    patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", "secret"),
                    patch.object(api_uploads.tools, "access_mods", AsyncMock(return_value=True)),
                    patch.object(api_uploads.tools, "create_transfer_jwt", return_value="token") as sign,
                    patch.object(api_uploads.catalog, "AsyncSessionLocal", return_value=session),
                ):
                    response = self.client.post("/uploads", json={
                        "kind": "mod_archive", "owner_type": "mod", "owner_id": 7,
                        "mode": mode, "format": fmt,
                    })
                    self.assertEqual(response.status_code, 201, response.text)
                    self.assertEqual(sign.call_args.args[0]["pack_format"], fmt)
                    self.assertEqual(sign.call_args.args[0]["mode"], mode)

    def test_mod_upload_rejects_old_repacking_options(self) -> None:
        for extra, expected in (({"compression_level": 3}, 422), ({"format": "exe"}, 400), ({"format": "gz"}, 400)):
            with self.subTest(extra=extra), \
                 patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", "secret"), \
                 patch.object(api_uploads.tools, "access_mods", AsyncMock()) as access:
                response = self.client.post("/uploads", json={
                    "kind": "mod_archive", "owner_type": "mod", "owner_id": 7,
                    "mode": "create", **extra,
                })
                self.assertEqual(response.status_code, expected)
                access.assert_not_awaited()

    def test_mod_archive_create_rejects_published_mod(self) -> None:
        mod = SimpleNamespace(
            id=7,
            condition=0,
            source="local",
            source_id=None,
            game=None,
            name="Published mod",
            description="Desc",
            public=0,
        )
        session = _MutableSession(get_map={sql_catalog.Mod: mod})

        with patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", "secret", create=True), patch.object(
            api_uploads.tools,
            "access_mods",
            AsyncMock(return_value=True),
        ), patch.object(
            api_uploads.tools,
            "create_transfer_jwt",
            side_effect=AssertionError("token should not be created"),
        ), patch.object(
            api_uploads.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.post(
                "/uploads",
                json={
                    "kind": "mod_archive",
                    "owner_type": "mod",
                    "owner_id": 7,
                    "mode": "create",
                },
            )

        self.assertEqual(response.status_code, 412)
        body = response.json()
        self.assertEqual(body["code"], "MOD_UPLOAD_MODE_MISMATCH")
        self.assertEqual(session.commit_count, 0)

    def test_mod_archive_replace_rejects_draft_mod(self) -> None:
        mod = SimpleNamespace(
            id=7,
            condition=1,
            source="local",
            source_id=None,
            game=None,
            name="Draft mod",
            description="Desc",
            public=0,
        )
        session = _MutableSession(get_map={sql_catalog.Mod: mod})

        with patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", "secret", create=True), patch.object(
            api_uploads.tools,
            "access_mods",
            AsyncMock(return_value=True),
        ), patch.object(
            api_uploads.tools,
            "create_transfer_jwt",
            side_effect=AssertionError("token should not be created"),
        ), patch.object(
            api_uploads.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.post(
                "/uploads",
                json={
                    "kind": "mod_archive",
                    "owner_type": "mod",
                    "owner_id": 7,
                    "mode": "replace",
                },
            )

        self.assertEqual(response.status_code, 412)
        body = response.json()
        self.assertEqual(body["code"], "MOD_UPLOAD_MODE_MISMATCH")
        self.assertEqual(session.commit_count, 0)

    def test_get_upload_reads_persisted_row_when_cache_is_empty(self) -> None:
        upload_row = SimpleNamespace(
            id="job-db",
            kind="mod_archive",
            status="created",
            transfer_url="https://storage.example/transfer/upload?token=abc",
            ws_url="wss://storage.example/transfer/ws/job-db?token=abc",
            expires_at=datetime.datetime(2026, 4, 27, 12, 15, 0, tzinfo=datetime.timezone.utc),
            owner_type="mod",
            owner_id=7,
            mode="create",
            resource_id=None,
        )
        session = _MutableSession(get_map={sql_catalog.UploadJob: upload_row})
        access_mods = AsyncMock(return_value=True)

        with patch.object(
            api_uploads.tools,
            "access_mods",
            access_mods,
        ), patch.object(
            api_uploads.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.get("/uploads/job-db")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "created")
        self.assertEqual(set(body.keys()), {"status", "expires_at"})
        self.assertEqual(api_uploads.UPLOAD_JOBS["job-db"].status, "created")
        access_mods.assert_awaited_once()
        self.assertEqual(access_mods.await_args.kwargs["mods_ids"], [7])
        self.assertTrue(access_mods.await_args.kwargs["edit"])

    def test_renew_upload_credential_revalidates_access_and_preserves_target(self) -> None:
        secret = "test-only-transfer-secret-with-enough-entropy"
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        old_claims = {"job_id":"abcd1234", "iss":"manager", "aud":"storage", "iat":now-600, "exp":now-300,
                      "transfer_kind":"archive", "mod_id":7, "mode":"create", "pack_format":"zip"}
        expired = api_uploads.jwt.encode(old_claims, secret, algorithm="HS256")
        job = UploadRead(id="abcd1234", kind="mod_archive", status="created", transfer_url=f"https://storage.example/transfer/upload?token={expired}", ws_url="", owner_type="mod", owner_id=7, mode="create")
        access = AsyncMock(return_value=True)
        row = SimpleNamespace(**job.model_dump())
        session = _MutableSession(get_map={sql_catalog.UploadJob: row})
        with patch.object(api_uploads, "_load_job", AsyncMock(return_value=job)), \
             patch.object(api_uploads.tools, "access_mods", access), \
             patch.object(api_uploads.catalog, "AsyncSessionLocal", return_value=session), \
             patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", secret), \
             patch.object(api_uploads.config, "TRANSFER_JWT_TTL_SECONDS", 300), \
             patch.object(api_uploads.config, "STORAGE_URL", "https://storage.example"):
            response = self.client.post("/uploads/abcd1234/credential")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["transfer_url"].startswith("https://storage.example/transfer/upload?"))
        self.assertTrue(response.json()["ws_url"].startswith("https://storage.example/transfer/ws/"))
        token = api_uploads.parse_qs(api_uploads.urlsplit(response.json()["transfer_url"]).query)["token"][0]
        renewed = api_uploads.jwt.decode(token, secret, algorithms=["HS256"], audience="storage", issuer="manager")
        for name in ("job_id", "transfer_kind", "mod_id", "mode", "pack_format"):
            self.assertEqual(renewed[name], old_claims[name])
        self.assertGreater(renewed["exp"], now)
        self.assertEqual(session.commit_count, 1)
        self.assertGreater(row.expires_at.timestamp(), now)
        access.assert_awaited_once()

    def test_renew_upload_credential_rejects_wrong_signature_and_finished_job(self) -> None:
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        token = api_uploads.jwt.encode({"job_id":"abcd1234", "iss":"manager", "aud":"storage", "exp":now-10}, "wrong-secret-with-enough-entropy", algorithm="HS256")
        job = UploadRead(id="abcd1234", kind="mod_archive", status="created", transfer_url=f"https://storage.example/transfer/upload?token={token}", ws_url="", owner_type="mod", owner_id=7, mode="create")
        with patch.object(api_uploads, "_load_job", AsyncMock(return_value=job)), \
             patch.object(api_uploads.tools, "access_mods", AsyncMock(return_value=True)), \
             patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", "test-only-transfer-secret-with-enough-entropy"), \
             patch.object(api_uploads.config, "TRANSFER_JWT_TTL_SECONDS", 300):
            self.assertEqual(self.client.post("/uploads/abcd1234/credential").status_code, 500)
        with patch.object(api_uploads, "_load_job", AsyncMock(return_value=job.model_copy(update={"status":"completed"}))), \
             patch.object(api_uploads.tools, "access_mods", AsyncMock(return_value=True)):
            self.assertEqual(self.client.post("/uploads/abcd1234/credential").status_code, 409)
        with patch.object(api_uploads, "_load_job", AsyncMock(return_value=job)), \
             patch.object(api_uploads.tools, "access_mods", AsyncMock(side_effect=HTTPException(status_code=403))):
            self.assertEqual(self.client.post("/uploads/abcd1234/credential").status_code, 403)

    def test_get_upload_refreshes_status_changed_by_another_worker(self) -> None:
        cached = UploadRead(
            id="job-db", kind="mod_archive", status="created",
            transfer_url="https://storage.example/upload",
            ws_url="wss://storage.example/ws/job-db",
            owner_type="mod", owner_id=7, mode="create",
        )
        api_uploads.UPLOAD_JOBS[cached.id] = cached
        row = SimpleNamespace(**cached.model_dump())
        row.status = "completed"
        session = _MutableSession(get_map={sql_catalog.UploadJob: row})
        with patch.object(api_uploads.tools, "access_mods", AsyncMock(return_value=True)), \
             patch.object(api_uploads.catalog, "AsyncSessionLocal", return_value=session):
            response = self.client.get("/uploads/job-db")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "completed")

    def test_profile_patch_allows_clearing_mute_until(self) -> None:
        profile_row = SimpleNamespace(
            id=7,
            username="User",
            about="About",
            avatar_url="",
            grade="Member",
            comments=0,
            author_mods=0,
            registration_date=datetime.datetime(2026, 4, 1, 0, 0, 0),
            reputation=0,
            mute_until=datetime.datetime(2026, 5, 1, 0, 0, 0),
        )
        session = _MutableSession(get_map={sql_account.Account: profile_row})

        access_result = SimpleNamespace(
            authenticated=True,
            owner_id=1,
            edit=SimpleNamespace(
                rights=SimpleNamespace(value=False),
                nickname=SimpleNamespace(value=True, reason="", reason_code=""),
                description=SimpleNamespace(value=True, reason="", reason_code=""),
                grade=SimpleNamespace(value=True, reason="", reason_code=""),
                mute=SimpleNamespace(value=True, reason="", reason_code=""),
            ),
        )

        with patch.object(
            api_profile.tools,
            "access_profile",
            AsyncMock(return_value=access_result),
        ), patch.object(
            api_profile.account,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.patch(
                "/profiles/7",
                json={"mute_until": None},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(profile_row.mute_until)
        body = response.json()
        self.assertEqual(body["id"], 7)
        self.assertFalse(body["mute"])

    def test_profile_patch_rejects_self_mute_via_access(self) -> None:
        profile_row = SimpleNamespace(
            id=7,
            username="User",
            about="About",
            avatar_url="",
            grade="Member",
            comments=0,
            author_mods=0,
            registration_date=datetime.datetime(2026, 4, 1, 0, 0, 0),
            reputation=0,
            mute_until=None,
        )
        session = _MutableSession(get_map={sql_account.Account: profile_row})

        access_result = SimpleNamespace(
            authenticated=True,
            owner_id=7,
            admin=False,
            edit=SimpleNamespace(
                rights=SimpleNamespace(value=False),
                nickname=SimpleNamespace(value=True, reason="", reason_code=""),
                description=SimpleNamespace(value=True, reason="", reason_code=""),
                grade=SimpleNamespace(value=True, reason="", reason_code=""),
                mute=SimpleNamespace(
                    value=False,
                    reason="Нельзя назначить мут своему профилю.",
                    reason_code="forbidden",
                ),
                password=SimpleNamespace(value=True, reason="", reason_code=""),
            ),
        )

        with patch.object(
            api_profile.tools,
            "access_profile",
            AsyncMock(return_value=access_result),
        ), patch.object(
            api_profile.account,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.patch(
                "/profiles/7",
                json={"mute_until": datetime.datetime(2026, 5, 1, 0, 0, 0).isoformat()},
            )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "FORBIDDEN")

    def test_profile_patch_username_cooldown_for_self(self) -> None:
        profile_row = SimpleNamespace(
            id=7,
            username="User",
            about="About",
            avatar_url="",
            grade="Member",
            comments=0,
            author_mods=0,
            registration_date=datetime.datetime(2026, 4, 1, 0, 0, 0),
            reputation=0,
            mute_until=None,
            last_username_reset=datetime.datetime(2026, 4, 27, 0, 0, 0),
        )
        session = _MutableSession(get_map={sql_account.Account: profile_row})

        access_result = SimpleNamespace(
            authenticated=True,
            owner_id=7,
            admin=False,
            edit=SimpleNamespace(
                rights=SimpleNamespace(value=False),
                nickname=SimpleNamespace(
                    value=False,
                    reason="Смена никнейма пока недоступна: после последнего изменения действует задержка.",
                    reason_code="cooldown",
                ),
                description=SimpleNamespace(value=True, reason="", reason_code=""),
                grade=SimpleNamespace(value=True, reason="", reason_code=""),
                mute=SimpleNamespace(value=True, reason="", reason_code=""),
                password=SimpleNamespace(value=True, reason="", reason_code=""),
            ),
        )

        with patch.object(
            api_profile.tools,
            "access_profile",
            AsyncMock(return_value=access_result),
        ), patch.object(
            api_profile.account,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.patch(
                "/profiles/7",
                json={"username": "NewName"},
            )

        self.assertEqual(response.status_code, 412)
        self.assertEqual(response.json()["code"], "PRECONDITION_FAILED")

    def test_profile_password_patch_enforces_cooldown(self) -> None:
        profile_row = SimpleNamespace(
            id=7,
            username="User",
            about="About",
            avatar_url="",
            grade="Member",
            comments=0,
            author_mods=0,
            registration_date=datetime.datetime(2026, 4, 1, 0, 0, 0),
            reputation=0,
            mute_until=None,
            last_password_reset=datetime.datetime.now() - datetime.timedelta(minutes=1),
            password_hash="old-hash",
        )
        session = _MutableSession(get_map={sql_account.Account: profile_row})

        access_result = SimpleNamespace(
            authenticated=True,
            owner_id=7,
            admin=False,
            edit=SimpleNamespace(
                rights=SimpleNamespace(value=False),
                nickname=SimpleNamespace(value=True, reason="", reason_code=""),
                description=SimpleNamespace(value=True, reason="", reason_code=""),
                grade=SimpleNamespace(value=True, reason="", reason_code=""),
                mute=SimpleNamespace(value=True, reason="", reason_code=""),
                password=SimpleNamespace(
                    value=False,
                    reason="Смена пароля пока недоступна: после последнего изменения действует задержка.",
                    reason_code="cooldown",
                ),
            ),
        )

        with patch.object(
            api_profile.tools,
            "access_profile",
            AsyncMock(return_value=access_result),
        ), patch.object(
            api_profile.account,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.patch(
                "/profiles/7/password",
                json={"new_password": "new-password"},
            )

        self.assertEqual(response.status_code, 412)
        self.assertEqual(response.json()["code"], "PRECONDITION_FAILED")

    def test_password_addition_is_reported_but_password_change_is_not(self) -> None:
        for old_password, expect_event in [(None, True), ("existing-hash", False)]:
            row = SimpleNamespace(id=7, username="active", password_hash=old_password, last_password_reset=None)
            session = _MutableSession(get_map={sql_account.Account: row})
            access = SimpleNamespace(authenticated=True, owner_id=7, edit=SimpleNamespace(password=SimpleNamespace(value=True)))
            with self.subTest(old_password=old_password), patch.object(api_profile.tools, "access_profile", AsyncMock(return_value=access)), patch.object(api_profile.account, "AsyncSessionLocal", return_value=session):
                response = self.client.patch("/profiles/7/password", json={"new_password": "new-password"})
            self.assertEqual(response.status_code, 204)
            marker = response.cookies.get(api_session.AUTH_ANALYTICS_COOKIE)
            if expect_event:
                self.assertRegex(marker or "", r"^linked\.password\.7\.[a-f0-9]{16}$")
            else:
                self.assertIsNone(marker)

    def test_dedup_failure_is_durable_and_duplicate_is_acknowledged(self) -> None:
        job = UploadRead(id="job-archive", kind="mod_archive", status="created",
                         transfer_url="https://storage.example/transfer/upload",
                         ws_url="wss://storage.example/transfer/ws/job-archive",
                         owner_type="mod", owner_id=7, mode="create")
        api_uploads.UPLOAD_JOBS[job.id] = job
        row = SimpleNamespace(id=job.id, status="created")
        session = _MutableSession(get_map={sql_catalog.UploadJob: row})
        callback = {"job_id": job.id, "transfer_kind": "archive", "status": "failed",
                    "mod_id": 7, "storage_layout": "dedup-v1"}
        with patch.object(api_uploads.tools, "decode_transfer_jwt", return_value=callback), \
             patch.object(api_uploads.catalog, "AsyncSessionLocal", return_value=session), \
             patch.object(session, "commit", AsyncMock(side_effect=[RuntimeError("database failure"), None, None])):
            with self.assertRaises(RuntimeError):
                self.client.post("/internal/storage/transfer-completions", headers={"Authorization": "Bearer callback-token"})
            self.assertEqual(api_uploads.UPLOAD_JOBS[job.id].status, "created")
            # The fake session does not implement database rollback.
            row.status = "created"
            response = self.client.post("/internal/storage/transfer-completions", headers={"Authorization": "Bearer callback-token"})
            self.assertEqual(response.status_code, 202)
            self.assertEqual(api_uploads.UPLOAD_JOBS[job.id].status, "failed")
            self.assertEqual(row.status, "failed")
            response = self.client.post("/internal/storage/transfer-completions", headers={"Authorization": "Bearer callback-token"})
            self.assertEqual(response.status_code, 200)

    def test_transfer_completion_requires_storage_issuer(self) -> None:
        secret = "local-test-secret-for-transfer-metadata"
        with patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", secret):
            verify = api_uploads.tools.decode_transfer_jwt
            for issuer, audience, accepted in (
                ("storage", "manager", True),
                ("manager", "manager", False),
                ("storage", "storage", False),
            ):
                with self.subTest(issuer=issuer, audience=audience):
                    token = api_uploads.tools.create_transfer_jwt(
                        {"job_id": "test-job"}, audience, 60, issuer
                    )
                    result = verify(token, audience="manager", issuer="storage")
                    self.assertEqual(result is not None, accepted)

    def test_completion_without_new_storage_layout_is_rejected(self) -> None:
        callback = {"job_id": "old-job", "transfer_kind": "archive", "status": "success", "mod_id": 7}
        with patch.object(api_uploads.tools, "decode_transfer_jwt", return_value=callback), \
             patch.object(api_uploads.tools, "storage_job_move", AsyncMock()) as move:
            response = self.client.post("/internal/storage/transfer-completions", headers={"Authorization": "Bearer callback-token"})
        self.assertEqual(response.status_code, 403)
        move.assert_not_awaited()

    def test_dedup_success_callback_is_acknowledged_after_durable_move_failure(self) -> None:
        job = UploadRead(id="job-archive", kind="mod_archive", status="failed",
                         transfer_url="https://storage.example/upload", ws_url="wss://storage.example/ws",
                         owner_type="mod", owner_id=7, mode="create")
        api_uploads.UPLOAD_JOBS[job.id] = job
        row = SimpleNamespace(id=job.id, status="failed")
        session = _MutableSession(get_map={sql_catalog.UploadJob: row})
        callback = {"job_id":job.id, "transfer_kind":"archive", "status":"success", "mod_id":7, "storage_layout":"dedup-v1"}
        move = AsyncMock()
        with patch.object(api_uploads.tools, "decode_transfer_jwt", return_value=callback), \
             patch.object(api_uploads.tools, "storage_job_move", move), \
             patch.object(api_uploads.catalog, "AsyncSessionLocal", return_value=session):
            response = self.client.post("/internal/storage/transfer-completions", headers={"Authorization":"Bearer callback-token"})
        self.assertEqual(response.status_code, 200)
        move.assert_not_awaited()

    def test_dedup_move_pending_or_lost_reply_keeps_upload_retryable(self) -> None:
        for first in [(202, {"status": "pending"}, False), (503, {}, False), TimeoutError("lost reply")]:
            with self.subTest(first=first):
                mod = SimpleNamespace(id=7, name="Mod", description="Desc", public=0,
                                      condition=1, source="local", source_id=None,
                                      game=None, size_direct=0, size_torrent=0, size_unpacked=None)
                row = SimpleNamespace(id="job-archive", status="created", kind="mod_archive",
                                      owner_type="mod", owner_id=7, mode="create")
                session = _MutableSession(get_map={sql_catalog.Mod: mod, sql_catalog.UploadJob: row})
                api_uploads.UPLOAD_JOBS["job-archive"] = UploadRead(
                    id="job-archive", kind="mod_archive", status="created",
                    transfer_url="https://storage.example/transfer/upload",
                    ws_url="wss://storage.example/transfer/ws/job-archive",
                    owner_type="mod", owner_id=7, mode="create",
                )
                callback = {"job_id": "job-archive", "transfer_kind": "archive", "status": "success",
                            "mod_id": 7, "mode": "create", "pack_format": "zip", "storage_layout": "dedup-v1"}
                with patch.object(api_uploads.tools, "decode_transfer_jwt", return_value=callback), \
                     patch.object(api_uploads.tools, "storage_job_move", AsyncMock(side_effect=[first, (200, {"direct_bytes": 321, "torrent_bytes": 250, "unpacked_bytes": 654}, True)])), \
                     patch.object(api_uploads.mod_events, "enqueue_mod_event", AsyncMock()), \
                     patch.object(api_uploads.catalog, "AsyncSessionLocal", return_value=session):
                    response = self.client.post("/internal/storage/transfer-completions", headers={"Authorization": "Bearer callback-token"})
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.headers["retry-after"], "2")
                    self.assertEqual(api_uploads.UPLOAD_JOBS["job-archive"].status, "created")
                    self.assertEqual(mod.condition, 1)
                    response = self.client.post("/internal/storage/transfer-completions", headers={"Authorization": "Bearer callback-token"})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(api_uploads.UPLOAD_JOBS["job-archive"].status, "completed")
                    self.assertEqual(mod.size_direct, 321)
                    # A different worker can still have an outdated cached job.
                    api_uploads.UPLOAD_JOBS["job-archive"] = api_uploads.UPLOAD_JOBS["job-archive"].model_copy(update={"status": "created"})
                    response = self.client.post("/internal/storage/transfer-completions", headers={"Authorization": "Bearer callback-token"})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(row.status, "completed")

    def test_archive_move_with_invalid_sizes_is_retried_without_publishing(self) -> None:
        for result in ({}, {"direct_bytes": 0, "torrent_bytes": 0, "unpacked_bytes": 7},
                       {"direct_bytes": 321}, {"direct_bytes": 321, "torrent_bytes": 250, "unpacked_bytes": -1}):
            with self.subTest(result=result):
                mod = SimpleNamespace(id=7, name="Mod", description="Desc", public=0,
                                      condition=1, source="local", source_id=None,
                                      game=None, size_direct=0, size_torrent=0, size_unpacked=None)
                row = SimpleNamespace(id="job-archive", status="created", kind="mod_archive",
                                      owner_type="mod", owner_id=7, mode="create",
                                      transfer_url="https://storage.example/transfer/upload",
                                      ws_url="wss://storage.example/transfer/ws/job-archive")
                session = _MutableSession(get_map={sql_catalog.Mod: mod, sql_catalog.UploadJob: row})
                callback = {"job_id": row.id, "transfer_kind": "archive", "status": "success",
                            "mod_id": 7, "mode": "create", "pack_format": "zip",
                            "storage_layout": "dedup-v1", "bytes": 321, "unpacked_bytes": 654}
                with patch.object(api_uploads.tools, "decode_transfer_jwt", return_value=callback), \
                     patch.object(api_uploads.tools, "storage_job_move", AsyncMock(return_value=(200, result, True))), \
                     patch.object(api_uploads.mod_events, "enqueue_mod_event", AsyncMock()) as publish, \
                     patch.object(api_uploads.catalog, "AsyncSessionLocal", return_value=session):
                    response = self.client.post("/internal/storage/transfer-completions", headers={"Authorization": "Bearer callback-token"})
                self.assertEqual(response.status_code, 503)
                self.assertEqual(row.status, "created")
                self.assertEqual(mod.condition, 1)
                publish.assert_not_awaited()

    def test_dedup_move_conflict_does_not_overwrite_concurrent_success(self) -> None:
        mod = SimpleNamespace(id=7, name="Mod", description=None, public=0,
                              condition=1, source="local", source_id=None,
                              game=None, size_direct=0, size_torrent=0, size_unpacked=None)
        row = SimpleNamespace(id="job-archive", status="created", kind="mod_archive",
                              owner_type="mod", owner_id=7, mode="create")
        session = _MutableSession(get_map={sql_catalog.Mod: mod, sql_catalog.UploadJob: row})
        api_uploads.UPLOAD_JOBS[row.id] = UploadRead(
            id=row.id, kind="mod_archive", status="created",
            transfer_url="https://storage.example/upload", ws_url="wss://storage.example/ws",
            owner_type="mod", owner_id=7, mode="create",
        )
        callback = {"job_id": row.id, "transfer_kind": "archive", "status": "success",
                    "mod_id": 7, "mode": "create", "pack_format": "zip", "storage_layout": "dedup-v1"}

        async def conflicting_move(**_kwargs):
            row.status = "completed"  # Another worker committed first.
            return 409, {}, False

        with patch.object(api_uploads.tools, "decode_transfer_jwt", return_value=callback), \
             patch.object(api_uploads.tools, "storage_job_move", side_effect=conflicting_move), \
             patch.object(api_uploads.catalog, "AsyncSessionLocal", return_value=session):
            response = self.client.post("/internal/storage/transfer-completions", headers={"Authorization": "Bearer callback-token"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(row.status, "completed")

    def test_dedup_avatar_waits_for_confirmed_move(self) -> None:
        row = SimpleNamespace(
            id="job-avatar",
            status="created",
            kind="profile_avatar",
            owner_type="profile",
            owner_id=7,
            mode="replace",
            resource_id=None,
        )
        user = SimpleNamespace(id=7, avatar_url="", username="active")
        catalog_session = _MutableSession(get_map={sql_catalog.UploadJob: row})
        account_session = _MutableSession(get_map={sql_account.Account: user})
        api_uploads.UPLOAD_JOBS[row.id] = UploadRead(
            id=row.id,
            kind=row.kind,
            status="created",
            transfer_url="https://storage.example/upload",
            ws_url="wss://storage.example/ws",
            owner_type="profile",
            owner_id=7,
            mode="replace",
        )
        callback = {
            "job_id": row.id,
            "transfer_kind": "img",
            "status": "success",
            "storage_layout": "dedup-v1",
            "storage_type": "avatar",
            "callback_action": "avatar_set",
            "callback_context": {"user_id": 7},
            "target_path": "7.webp",
        }
        move = AsyncMock(
            side_effect=[(202, {}, False), (200, {"final_bytes": 52}, True)]
        )
        with (
            patch.object(
                api_uploads.tools, "decode_transfer_jwt", return_value=callback
            ),
            patch.object(api_uploads.tools, "storage_job_move", move),
            patch.object(
                api_uploads.catalog, "AsyncSessionLocal", return_value=catalog_session
            ),
            patch.object(
                api_uploads.account, "AsyncSessionLocal", return_value=account_session
            ),
        ):
            first = self.client.post(
                "/internal/storage/transfer-completions",
                headers={"Authorization": "Bearer callback-token"},
            )
            self.assertEqual(first.status_code, 503)
            self.assertEqual(user.avatar_url, "")
            self.assertEqual(row.status, "created")
            second = self.client.post(
                "/internal/storage/transfer-completions",
                headers={"Authorization": "Bearer callback-token"},
            )
            self.assertEqual(second.status_code, 200)
            self.assertEqual(user.avatar_url, "local.webp")
            self.assertEqual(row.status, "completed")
            duplicate = self.client.post(
                "/internal/storage/transfer-completions",
                headers={"Authorization": "Bearer callback-token"},
            )
            self.assertEqual(duplicate.status_code, 200)
            self.assertEqual(move.await_count, 2)

    def test_dedup_resource_is_published_with_completed_job(self) -> None:
        row = SimpleNamespace(
            id="job-resource",
            status="created",
            kind="resource_image",
            owner_type="resource",
            owner_id=42,
            mode="create",
            resource_id=12,
        )
        resource = SimpleNamespace(
            id=12,
            owner_type="mods",
            owner_id=42,
            url="",
            size=None,
            date_event=None,
            sort_order=0,
        )
        session = _MutableSession(
            get_map={sql_catalog.UploadJob: row, sql_catalog.Resource: resource}
        )
        api_uploads.UPLOAD_JOBS[row.id] = UploadRead(
            id=row.id,
            kind=row.kind,
            status="created",
            transfer_url="https://storage.example/upload",
            ws_url="wss://storage.example/ws",
            owner_type="resource",
            owner_id=42,
            mode="create",
            resource_id=12,
        )
        callback = {
            "job_id": row.id,
            "transfer_kind": "img",
            "status": "success",
            "storage_layout": "dedup-v1",
            "storage_type": "resource",
            "callback_action": "resource_add",
            "callback_context": {"resource_id": 12},
            "target_path": "mods/42/12.webp",
            "resource_sort_order": 3,
        }
        with (
            patch.object(
                api_uploads.tools, "decode_transfer_jwt", return_value=callback
            ),
            patch.object(
                api_uploads.tools,
                "storage_job_move",
                AsyncMock(return_value=(200, {"final_bytes": 52}, True)),
            ),
            patch.object(
                api_uploads.catalog, "AsyncSessionLocal", return_value=session
            ),
        ):
            response = self.client.post(
                "/internal/storage/transfer-completions",
                headers={"Authorization": "Bearer callback-token"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            (resource.url, resource.size, resource.sort_order, row.status),
            ("local/mods/42/12.webp", 52, 3, "completed"),
        )

    def test_archive_transfer_completion_updates_mod_and_game(self) -> None:
        mod = SimpleNamespace(
            id=7,
            name="Mod",
            description="Desc",
            public=0,
            condition=1,
            source="steam",
            source_id=99,
            game=1,
            size_direct=0, size_torrent=0,
            size_unpacked=None,
        )
        game = SimpleNamespace(id=1, mods_count=3)
        session = _MutableSession(
            get_map={
                sql_catalog.Mod: mod,
                sql_catalog.Game: game,
                sql_catalog.UploadJob: SimpleNamespace(id="job-archive", status="created", kind="mod_archive", owner_type="mod", owner_id=7, mode="create"),
            }
        )
        api_uploads.UPLOAD_JOBS["job-archive"] = UploadRead(
            id="job-archive",
            kind="mod_archive",
            status="created",
            transfer_url="https://storage.example/transfer/upload",
            ws_url="wss://storage.example/transfer/ws/job-archive",
            owner_type="mod",
            owner_id=7,
            mode="create",
        )

        with patch.object(
            api_uploads.tools,
            "decode_transfer_jwt",
            return_value={
                "job_id": "job-archive",
                "transfer_kind": "archive",
                "storage_layout": "dedup-v1",
                "status": "success",
                "mod_id": 7,
                "mode": "create",
                "pack_format": "tar.zst",
                "bytes": 123,
                "unpacked_bytes": 456,
            },
        ), patch.object(
            api_uploads.tools,
            "storage_job_move",
            AsyncMock(return_value=(200, {"direct_bytes": 321, "torrent_bytes": 250, "unpacked_bytes": 654}, True)),
        ) as move, patch.object(
            api_uploads.mod_events,
            "enqueue_mod_event",
            AsyncMock(return_value=None),
        ), patch.object(
            api_uploads.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ), patch.object(
            api_uploads.account,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.post(
                "/internal/storage/transfer-completions",
                headers={"Authorization": "Bearer callback-token"},
            )

        self.assertEqual(response.status_code, 200)
        move.assert_awaited_once_with(job_id="job-archive", type="archive", path="mods/7/main.zip")
        self.assertEqual(mod.condition, 0)
        self.assertEqual(mod.size_direct, 321)
        self.assertEqual(mod.size_torrent, 250)
        self.assertEqual(mod.size_unpacked, 654)
        self.assertEqual(game.mods_count, 4)
        self.assertEqual(api_uploads.UPLOAD_JOBS["job-archive"].status, "completed")
        self.assertEqual(session.commit_count, 1)
        self.assertTrue(any(isinstance(stmt, Update) for stmt in session.execute_statements))

    def test_archive_transfer_completion_deletes_conflicting_archive(self) -> None:
        mod = SimpleNamespace(
            id=7,
            name="Mod",
            description="Desc",
            public=0,
            condition=1,
            source="steam",
            source_id=99,
            game=1,
            size_direct=0, size_torrent=0,
            size_unpacked=None,
        )
        conflict_mod = SimpleNamespace(id=8)
        session = _MutableSession(
            scalar_values=[conflict_mod.id],
            get_map={
                sql_catalog.Mod: mod,
                sql_catalog.UploadJob: SimpleNamespace(id="job-archive", status="created", kind="mod_archive", owner_type="mod", owner_id=7, mode="create"),
            },
        )
        api_uploads.UPLOAD_JOBS["job-archive"] = UploadRead(
            id="job-archive",
            kind="mod_archive",
            status="created",
            transfer_url="https://storage.example/transfer/upload",
            ws_url="wss://storage.example/transfer/ws/job-archive",
            owner_type="mod",
            owner_id=7,
            mode="create",
        )

        storage_delete = AsyncMock(return_value=True)

        with patch.object(
            api_uploads.tools,
            "decode_transfer_jwt",
            return_value={
                "job_id": "job-archive",
                "transfer_kind": "archive",
                "storage_layout": "dedup-v1",
                "status": "success",
                "mod_id": 7,
                "pack_format": "zip",
                "mode": "create",
                "bytes": 123,
                "unpacked_bytes": 456,
            },
        ), patch.object(
            api_uploads.tools,
            "storage_job_move",
            AsyncMock(return_value=(200, {"direct_bytes": 321, "torrent_bytes": 250, "unpacked_bytes": 654}, True)),
        ), patch.object(
            api_uploads.tools,
            "storage_file_delete",
            storage_delete,
        ), patch.object(
            api_uploads.mod_events,
            "enqueue_mod_event",
            AsyncMock(return_value=None),
        ), patch.object(
            api_uploads.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ), patch.object(
            api_uploads.account,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.post(
                "/internal/storage/transfer-completions",
                headers={"Authorization": "Bearer callback-token"},
            )

        self.assertEqual(response.status_code, 412)
        storage_delete.assert_awaited_once_with(type="archive", path="mods/7/main.zip")
        self.assertEqual(api_uploads.UPLOAD_JOBS["job-archive"].status, "failed")

    def test_archive_transfer_completion_is_idempotent_when_job_completed(self) -> None:
        upload_row = SimpleNamespace(
            id="job-archive",
            kind="mod_archive",
            status="completed",
            transfer_url="https://storage.example/transfer/upload",
            ws_url="wss://storage.example/transfer/ws/job-archive",
            expires_at=datetime.datetime(2026, 4, 27, 12, 15, 0, tzinfo=datetime.timezone.utc),
            owner_type="mod",
            owner_id=7,
            mode="create",
            resource_id=None,
        )
        session = _MutableSession(get_map={sql_catalog.UploadJob: upload_row})

        with patch.object(
            api_uploads.tools,
            "decode_transfer_jwt",
            return_value={
                "job_id": "job-archive",
                "transfer_kind": "archive",
                "storage_layout": "dedup-v1",
                "status": "success",
                "mod_id": 7,
            },
        ), patch.object(
            api_uploads.tools,
            "storage_job_move",
            AsyncMock(side_effect=AssertionError("move should not be called")),
        ), patch.object(
            api_uploads.mod_events,
            "enqueue_mod_event",
            AsyncMock(return_value=None),
        ), patch.object(
            api_uploads.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ), patch.object(
            api_uploads.account,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.post(
                "/internal/storage/transfer-completions",
                headers={"Authorization": "Bearer callback-token"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(upload_row.status, "completed")
        self.assertEqual(session.commit_count, 0)

    def test_archive_transfer_completion_acknowledges_durable_failure(self) -> None:
        upload_row = SimpleNamespace(
            id="job-archive",
            kind="mod_archive",
            status="failed",
            transfer_url="https://storage.example/transfer/upload",
            ws_url="wss://storage.example/transfer/ws/job-archive",
            expires_at=datetime.datetime(2026, 4, 27, 12, 15, 0, tzinfo=datetime.timezone.utc),
            owner_type="mod",
            owner_id=7,
            mode="create",
            resource_id=None,
        )
        session = _MutableSession(get_map={sql_catalog.UploadJob: upload_row})

        with patch.object(
            api_uploads.tools,
            "decode_transfer_jwt",
            return_value={
                "job_id": "job-archive",
                "transfer_kind": "archive",
                "storage_layout": "dedup-v1",
                "status": "success",
                "mod_id": 7,
            },
        ), patch.object(
            api_uploads.tools,
            "storage_job_move",
            AsyncMock(side_effect=AssertionError("move should not be called")),
        ), patch.object(
            api_uploads.mod_events,
            "enqueue_mod_event",
            AsyncMock(return_value=None),
        ), patch.object(
            api_uploads.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ), patch.object(
            api_uploads.account,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.post(
                "/internal/storage/transfer-completions",
                headers={"Authorization": "Bearer callback-token"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(upload_row.status, "failed")
        self.assertEqual(session.commit_count, 0)

    def test_patch_mod_clears_nullable_descriptions_without_stringifying_none(self) -> None:
        mod = SimpleNamespace(
            id=7,
            name="Mod",
            short_description="Old short",
            description="Old description",
            source="local",
            source_id=None,
            size_direct=0, size_torrent=0,
            size_unpacked=None,
            condition=1,
            public=0,
            adult=False,
            date_creation=datetime.datetime(2026, 4, 1, 0, 0, 0),
            date_update_file=datetime.datetime(2026, 4, 27, 0, 0, 0),
            date_edit=datetime.datetime(2026, 4, 27, 0, 0, 0),
            game=None,
            downloads=0,
        )
        session = _MutableSession(get_map={sql_catalog.Mod: mod})

        with patch.object(
            api_mod.tools,
            "access_mods",
            AsyncMock(return_value=True),
        ), patch.object(
            api_mod.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.patch(
                "/mods/7",
                json={
                    "short_description": None,
                    "description": None,
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(mod.short_description)
        self.assertIsNone(mod.description)
        body = response.json()
        self.assertNotIn("short_description", body)
        self.assertNotIn("description", body)

    def test_patch_mod_updates_game_counts_when_moving_published_mod(self) -> None:
        mod = SimpleNamespace(
            id=7,
            name="Mod",
            short_description="Short",
            description="Description",
            source="local",
            source_id=None,
            size_direct=0, size_torrent=0,
            size_unpacked=None,
            condition=0,
            public=0,
            adult=False,
            date_creation=datetime.datetime(2026, 4, 1, 0, 0, 0),
            date_update_file=datetime.datetime(2026, 4, 27, 0, 0, 0),
            date_edit=datetime.datetime(2026, 4, 27, 0, 0, 0),
            game=1,
            downloads=0,
        )
        old_game = SimpleNamespace(id=1, mods_count=3, condition=0)
        new_game = SimpleNamespace(id=2, mods_count=4, condition=0)
        session = _MutableSession(
            get_map={
                sql_catalog.Mod: mod,
                sql_catalog.Game: {
                    1: old_game,
                    2: new_game,
                },
            }
        )

        with patch.object(
            api_mod.tools,
            "access_mods",
            AsyncMock(return_value=True),
        ), patch.object(
            api_mod.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ), patch.object(
            api_mod.tools,
            "require_game_edit",
            AsyncMock(),
        ) as game_access:
            response = self.client.patch(
                "/mods/7",
                json={
                    "game_id": 2,
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(game_access.await_args.args[1], 2)
        self.assertEqual(mod.game, 2)
        self.assertEqual(old_game.mods_count, 2)
        self.assertEqual(new_game.mods_count, 5)
        self.assertEqual(session.commit_count, 1)

    def test_cleanup_expired_upload_jobs_removes_empty_resource_image_resources(self) -> None:
        upload_row = SimpleNamespace(
            id="job-resource",
            kind="resource_image",
            status="failed",
            transfer_url="https://storage.example/transfer/upload",
            ws_url="wss://storage.example/transfer/ws/job-resource",
            expires_at=datetime.datetime(2026, 4, 1, 0, 0, 0, tzinfo=datetime.timezone.utc),
            owner_type="resource",
            owner_id=7,
            mode="create",
            resource_id=10,
        )
        resource = SimpleNamespace(
            id=10,
            type="screenshot",
            url="",
            size=None,
            sort_order=0,
            date_event=None,
            owner_type="games",
            owner_id=7,
        )
        session = _MutableSession(
            execute_first_values=[[upload_row]],
            get_map={sql_catalog.Resource: resource},
        )
        app_main.upload_api.UPLOAD_JOBS["job-resource"] = UploadRead(
            id="job-resource",
            kind="resource_image",
            status="failed",
            transfer_url="https://storage.example/transfer/upload",
            ws_url="wss://storage.example/transfer/ws/job-resource",
            expires_at=upload_row.expires_at,
            owner_type="resource",
            owner_id=7,
            mode="create",
            resource_id=10,
        )

        with patch.object(
            app_main.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ):
            asyncio.run(app_main._cleanup_expired_upload_jobs_once())

        self.assertNotIn("job-resource", app_main.upload_api.UPLOAD_JOBS)
        self.assertTrue(
            any(
                isinstance(stmt, Delete)
                and stmt.table.name == sql_catalog.Resource.__tablename__
                for stmt in session.execute_statements
            )
        )
        self.assertTrue(
            any(
                isinstance(stmt, Delete)
                and stmt.table.name == sql_catalog.UploadJob.__tablename__
                for stmt in session.execute_statements
            )
        )
        self.assertEqual(session.commit_count, 1)

    def test_resource_image_completion_updates_sort_order_on_success(self) -> None:
        upload_row = SimpleNamespace(
            id="job-resource",
            kind="resource_image",
            status="created",
            transfer_url="https://storage.example/transfer/upload",
            ws_url="wss://storage.example/transfer/ws/job-resource",
            expires_at=datetime.datetime(2026, 4, 1, 0, 0, 0, tzinfo=datetime.timezone.utc),
            owner_type="resource",
            owner_id=7,
            mode="replace",
            resource_id=10,
        )
        resource = SimpleNamespace(
            id=10,
            type="screenshot",
            url="",
            size=None,
            sort_order=1,
            date_event=None,
            owner_type="games",
            owner_id=7,
        )
        session = _MutableSession(get_map={sql_catalog.Resource: resource, sql_catalog.UploadJob: upload_row})
        app_main.upload_api.UPLOAD_JOBS["job-resource"] = UploadRead(
            id="job-resource",
            kind="resource_image",
            status="created",
            transfer_url="https://storage.example/transfer/upload",
            ws_url="wss://storage.example/transfer/ws/job-resource",
            expires_at=upload_row.expires_at,
            owner_type="resource",
            owner_id=7,
            mode="replace",
            resource_id=10,
        )

        with patch.object(
            api_uploads.tools,
            "decode_transfer_jwt",
            return_value={
                "job_id": "job-resource",
                "transfer_kind": "img",
                "storage_layout": "dedup-v1",
                "status": "success",
                "storage_type": "resource",
                "callback_action": "resource_edit",
                "callback_context": {"resource_id": 10},
                "resource_sort_order": 33,
                "target_path": "games/7/10.webp",
            },
        ), patch.object(
            api_uploads.tools,
            "storage_job_move",
            AsyncMock(return_value=(200, {"final_bytes": 123}, True)),
        ), patch.object(
            api_uploads.catalog,
            "AsyncSessionLocal",
            return_value=session,
        ):
            response = self.client.post(
                "/internal/storage/transfer-completions",
                headers={"Authorization": "Bearer callback-token"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(resource.sort_order, 33)
        self.assertEqual(resource.url, "local/games/7/10.webp")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
