"""FV-11 a FV-15: montar un proyecto entero desde el cliente, y poder repetirlo sin duplicar nada."""

from __future__ import annotations

from typing import Any
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from foundry_mcp import server
from foundry_mcp.foundry import FoundryClient, FoundryError
from foundry_mcp.server import CARD_FIELDS, _repo_identity

CTX: Any = object()


def _area(id_: str, name: str, owner: str = "yo", personal: bool = False) -> dict[str, Any]:
    return {
        "id": id_, "name": name, "owner_id": owner, "is_personal": personal,
        "my_lenses": [], "description": "", "icon": None,
    }  # fmt: skip


class _Base(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.client = AsyncMock(spec=FoundryClient)
        self.client.me.return_value = {"id": "yo"}
        self.client.list_spaces.return_value = []
        parche = patch("foundry_mcp.server._prepare", return_value=self.client)
        parche.start()
        self.addCleanup(parche.stop)


class CreateSpaceTests(_Base):
    async def test_a_new_name_creates_it(self) -> None:
        self.client.create_space.return_value = _area("a1", "Kamay")
        out = await server.create_space(CTX, "  Kamay ")
        self.client.create_space.assert_awaited_once_with("Kamay")
        self.assertEqual((out["id"], out["created"], out["mine"]), ("a1", True, True))

    async def test_repeating_after_a_cut_returns_the_same_area(self) -> None:
        self.client.list_spaces.return_value = [_area("a1", "Kamay")]
        out = await server.create_space(CTX, "kamay")
        self.assertEqual((out["id"], out["created"]), ("a1", False))
        self.client.create_space.assert_not_awaited()

    async def test_ambiguous_names_are_listed_and_nothing_is_chosen(self) -> None:
        for areas in (
            [_area("a1", "Kamay"), _area("a2", "Kamay")],
            [_area("a1", "Kamay", owner="otra")],  # de otra persona: montar ahí sería una sorpresa
        ):
            self.client.list_spaces.return_value = areas
            with self.assertRaises(FoundryError) as e:
                await server.create_space(CTX, "Kamay")
            for a in areas:
                self.assertIn(a["id"], str(e.exception))
        self.client.create_space.assert_not_awaited()
        self.client.create_space.return_value = _area("a3", "Kamay")
        self.assertTrue((await server.create_space(CTX, "Kamay", allow_duplicate=True))["created"])

    async def test_the_personal_space_is_never_taken_for_an_area(self) -> None:
        self.client.list_spaces.return_value = [_area("p", "Personal", personal=True)]
        self.client.create_space.return_value = _area("a1", "Personal")
        self.assertEqual((await server.create_space(CTX, "Personal"))["id"], "a1")


class SpaceCardTests(_Base):
    async def test_by_id_or_name(self) -> None:
        self.client.list_spaces.return_value = [_area("a1", "Kamay"), _area("p", "Personal", personal=True)]
        self.assertEqual((await server.get_space(CTX, "a1"))["name"], "Kamay")
        self.assertTrue((await server.get_space(CTX, "personal"))["is_personal"])
        with self.assertRaises(FoundryError):
            await server.get_space(CTX, "nada")

    async def test_omitting_is_not_emptying(self) -> None:
        self.client.edit_space.return_value = _area("a1", "Kamay")
        await server.edit_space(CTX, "a1", description="Nueva")
        self.client.edit_space.assert_awaited_with("a1", {"description": "Nueva"})
        await server.edit_space(CTX, "a1", icon="")
        self.client.edit_space.assert_awaited_with("a1", {"icon": ""})
        with self.assertRaises(FoundryError):
            await server.edit_space(CTX, "a1")


class AiProfileTests(_Base):
    async def test_only_what_was_asked_travels(self) -> None:
        self.client.update_agent_profile.return_value = {"contexto": "x"}
        await server.edit_space_ai_profile(CTX, "a1", contexto="x")
        self.client.update_agent_profile.assert_awaited_once_with("a1", {"contexto": "x"})

    async def test_an_invalid_mode_saves_nothing(self) -> None:
        """El backend pondría «brainstorm» sin avisar: hay que pararlo antes."""
        with self.assertRaises(FoundryError) as e:
            await server.edit_space_ai_profile(CTX, "a1", contexto="x", default_mode="genio")
        self.assertIn("analista", str(e.exception))
        self.client.update_agent_profile.assert_not_awaited()


class RepoIdentityTests(TestCase):
    def test_web_and_git_addresses_are_the_same_repo(self) -> None:
        for url in (
            "https://github.com/Acme/App", "https://github.com/acme/app.git", "http://www.github.com/acme/app/",
            "git@github.com:acme/app.git", "ssh://git@github.com:22/acme/app", "https://yo@github.com/acme/app",
        ):  # fmt: skip
            self.assertEqual(_repo_identity(url), "github.com/acme/app", url)

    def test_what_is_not_remote_has_no_identity(self) -> None:
        for url in ("D:/proyectos/app", "./app", "app", "", "https://github.com/"):
            self.assertIsNone(_repo_identity(url), url)


class SpaceReposTests(_Base):
    async def test_each_repo_gets_its_own_outcome(self) -> None:
        nuevo = "https://github.com/acme/nuevo"
        self.client.list_space_repos.return_value = [{"id": "r1", "url": "https://github.com/acme/app"}]
        self.client.register_space_repo.side_effect = [[{"id": "r1"}, {"id": "r2"}], FoundryError("400: mal")]
        out = await server.add_space_repos(
            CTX, "a1",
            ["git@github.com:acme/app.git", nuevo, nuevo + ".git", "D:/local", "https://github.com/acme/roto"],
        )  # fmt: skip
        self.assertEqual(out["added"], [nuevo])
        self.assertEqual(out["already"], ["git@github.com:acme/app.git", nuevo + ".git"])
        self.assertEqual(out["pending"], ["D:/local"])
        self.assertEqual([e["url"] for e in out["errors"]], ["https://github.com/acme/roto"])
        self.assertEqual(len(out["repos"]), 2)

    async def test_remove_by_an_equivalent_address(self) -> None:
        self.client.list_space_repos.return_value = [{"id": "r1", "url": "https://github.com/acme/app"}]
        self.client.unregister_space_repo.return_value = []
        out = await server.remove_space_repo(CTX, "a1", "git@github.com:acme/app.git")
        self.client.unregister_space_repo.assert_awaited_once_with("a1", "r1")
        self.assertEqual((out["removed"]["id"], out["repos"]), ("r1", []))
        with self.assertRaises(FoundryError):
            await server.remove_space_repo(CTX, "a1", "https://github.com/acme/otro")


class BoardSettingsTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.client.get_initiative.return_value = {
            "id": "b1", "space_id": "a1", "title": "T", "key": "TT", "previous_keys": ["OLD"],
            "board": {
                "template": "kanban", "detail_view": "centro", "card_fields": None, "estimate_points": True,
                "sprint_weeks": 2, "sprint_capacity": None, "has_sprints": False, "columns": [],
            },
        }  # fmt: skip
        self.client.list_members.return_value = [{"user_id": "yo", "role": "viewer"}]

    async def test_reading_says_what_can_be_changed(self) -> None:
        out = await server.get_board_settings(CTX, "b1")
        self.assertEqual((out["key"], out["previous_keys"]), ("TT", ["OLD"]))
        self.assertEqual(out["card_fields"], list(CARD_FIELDS))
        self.assertFalse(out["can_edit"])  # observador
        self.assertFalse(out["sprints_in_use"])
        self.assertIn("lado", out["options"]["detail_view"])

    async def test_only_the_given_settings_travel(self) -> None:
        await server.edit_board_settings(CTX, "b1", detail_view="lado")
        self.client.edit_board.assert_awaited_once_with("b1", {"detail_view": "lado"})
        self.client.rename_board_key.assert_not_awaited()
        await server.edit_board_settings(CTX, "b1", estimate_points=False, sprint_capacity=0)
        self.client.edit_board.assert_awaited_with("b1", {"estimate_points": False, "sprint_capacity": None})

    async def test_a_bad_value_changes_nothing_not_even_the_key(self) -> None:
        for malo in (
            {"detail_view": "techo"}, {"template": "x"}, {"card_fields": ["x"]},
            {"sprint_weeks": 9}, {"title": " "}, {"title": "x" * 121}, {"sprint_capacity": 1000},
            {"sprint_capacity": -1},
        ):  # fmt: skip
            with self.assertRaises(FoundryError):
                await server.edit_board_settings(CTX, "b1", key="NEW", **malo)  # type: ignore[arg-type]
        self.client.rename_board_key.assert_not_awaited()
        self.client.edit_board.assert_not_awaited()

    async def test_the_longest_name_goes_through(self) -> None:
        """El servidor junta los espacios antes de contar: aquí se cuenta igual."""
        await server.edit_board_settings(CTX, "b1", title=f"  {'x' * 60}    {'y' * 59} ", sprint_capacity=999)
        enviado = self.client.edit_board.await_args.args[1]
        self.assertEqual((" ".join(enviado["title"].split()), enviado["sprint_capacity"]),
                         (f"{'x' * 60} {'y' * 59}", 999))  # fmt: skip

    async def test_a_half_saved_change_is_told(self) -> None:
        self.client.edit_board.side_effect = FoundryError("422", status=422)
        with self.assertRaises(FoundryError) as e:
            await server.edit_board_settings(CTX, "b1", key="NEW", sprint_capacity=5)
        self.assertIn("prefijo sí se cambió", str(e.exception))
