"""Permission set inheritance and profile overrides against an isolated DB."""

import datetime
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from open_workshop_manager import permissions, standarts
from open_workshop_manager.access import api_rights
from open_workshop_manager.social import api_profile
from open_workshop_manager.sql_logic import sql_account as account


class NamedPermissionsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(
                lambda c: account.Base.metadata.create_all(
                    c,
                    tables=[
                        account.RightsSet.__table__,
                        account.PermissionDefinition.__table__,
                        account.Account.__table__,
                    ],
                )
            )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as session:
            session.add_all(
                [
                    account.RightsSet(
                        id=1,
                        name="standard",
                        default_marker="default",
                        permissions="game:create=0,game:edit:author=1,mod:create=1",
                    ),
                    account.PermissionDefinition(code="game:create"),
                    account.PermissionDefinition(code="game:edit:author"),
                    account.PermissionDefinition(code="mod:create"),
                    account.Account(
                        id=7,
                        username="bot",
                        registration_date=datetime.datetime.now(),
                        permissions_override="mod:create=0",
                    ),
                ]
            )
        self.request = SimpleNamespace(url="http://local.test/profiles/7/rights")
        self.admin_access = SimpleNamespace(
            authenticated=True,
            edit=SimpleNamespace(
                rights=SimpleNamespace(value=True, reason="forbidden", reason_code="denied")
            ),
        )

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_default_and_personal_override_and_clear(self):
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_profile.tools,
                "access_profile",
                AsyncMock(return_value=self.admin_access),
            ),
        ):
            result = await api_profile.patch_profile_rights(
                self.request,
                7,
                api_profile.ProfileRightsPatch(permissions_override={"add":{"game:create":True}}),
            )
            self.assertEqual(
                permissions.parse_rules(result.permissions),
                {"game:create": True, "game:edit:author": True, "mod:create": False},
            )
            result = await api_profile.patch_profile_rights(
                self.request,
                7,
                api_profile.ProfileRightsPatch(permissions_override={"remove":["game:create"]}),
            )
            self.assertFalse(permissions.parse_rules(result.permissions)["game:create"])
            self.assertEqual(result.permissions_override, "mod:create=0")

    async def test_invalid_and_unknown_codes_do_not_change_rights(self):
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_profile.tools,
                "access_profile",
                AsyncMock(return_value=self.admin_access),
            ),
        ):
            for value in (
                {"add":{"mod:create":True}},
                {"add":{"game:unknown":True}},
                {"remove":["game:create"]},
            ):
                with (
                    self.subTest(value=value),
                    self.assertRaises(standarts.BadRequestError),
                ):
                    await api_profile.patch_profile_rights(
                        self.request,
                        7,
                        api_profile.ProfileRightsPatch(permissions_override=value),
                    )
        async with self.sessions() as session:
            self.assertEqual(
                (await session.get(account.Account, 7)).permissions_override,
                "mod:create=0",
            )

    async def test_set_assignment_and_default_set_changes(self):
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(api_rights.tools, "access_admin", AsyncMock()),
            patch.object(
                api_profile.tools,
                "access_profile",
                AsyncMock(return_value=self.admin_access),
            ),
        ):
            role = await api_rights.create_rights_set(
                self.request,
                api_rights.RightsSetCreate(name="bot", permissions="game:create=1"),
            )
            result = await api_profile.patch_profile_rights(
                self.request, 7, api_profile.ProfileRightsPatch(rights_set_id=role.id)
            )
            self.assertTrue(permissions.parse_rules(result.permissions)["game:create"])
            result = await api_profile.patch_profile_rights(
                self.request, 7, api_profile.ProfileRightsPatch(rights_set_id=None)
            )
            self.assertFalse(permissions.parse_rules(result.permissions)["game:create"])
            await api_rights.patch_rights_set(
                self.request, 1, api_rights.RightsSetPatch(permissions={"update":{"game:create":True}})
            )
        async with self.sessions() as session:
            self.assertTrue(
                permissions.parse_rules(
                    await permissions.effective_permissions(
                        session, await session.get(account.Account, 7)
                    )
                )["game:create"]
            )

    async def test_admin_required_to_update_other_account(self):
        self.admin_access.edit.rights.value = False
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_profile.tools,
                "access_profile",
                AsyncMock(return_value=self.admin_access),
            ),
        ):
            with self.assertRaises(standarts.ForbiddenError):
                await api_profile.patch_profile_rights(
                    self.request,
                    7,
                    api_profile.ProfileRightsPatch(permissions_override={"add":{"game:create":True}}),
                )

    async def test_new_permission_code_must_be_registered_and_well_formed(self):
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(api_rights.tools, "access_admin", AsyncMock()),
        ):
            with self.assertRaises(standarts.BadRequestError):
                await api_rights.create_permission_definition(
                    self.request, api_rights.PermissionDefinitionCreate(code="Bad Code")
                )
            await api_rights.create_permission_definition(
                self.request,
                api_rights.PermissionDefinitionCreate(code="game:review:any"),
            )
            role = await api_rights.create_rights_set(
                self.request,
                api_rights.RightsSetCreate(
                    name="reviewer", permissions="game:review:any=1"
                ),
            )
            self.assertEqual(role.permissions, "game:review:any=1")

    async def test_required_rights_sets_are_checked_at_startup(self):
        async with self.engine.connect() as conn:
            with self.assertRaisesRegex(RuntimeError, "game_moderator"):
                await permissions.validate_configured_sets(conn)
        async with self.sessions.begin() as session:
            session.add(account.PermissionDefinition(code="mod:admin:game"))
            session.add(
                account.RightsSet(
                    name="moderator",
                    default_marker="game_moderator",
                    permissions="mod:admin:game=1",
                )
            )
        async with self.engine.connect() as conn:
            await permissions.validate_configured_sets(conn)
