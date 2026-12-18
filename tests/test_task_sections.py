"""FNV-570. Las secciones son opcionales y solo cambian el Markdown enviado a Foundry."""

from __future__ import annotations

from typing import Any
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from foundry_mcp import server
from foundry_mcp.foundry import FoundryClient, FoundryError

SECTIONS = {
    "Cambios": ["Conserva **filtros**.", "Exporta `CSV`."],
    "Prueba": "1. Filtra.\n2. Descarga.",
}
MARKDOWN = "## Cambios\n\n- Conserva **filtros**.\n- Exporta `CSV`.\n\n## Prueba\n\n1. Filtra.\n2. Descarga."
TEXT = "Ya disponible.\n\n" + MARKDOWN


class SectionTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.client = AsyncMock(spec=FoundryClient)
        task = {"id": "t", "title": "Título", "description": "Anterior", "priority": "low", "kind": "tarea"}
        column = {"id": "c", "order": 0, "category": "todo", "tasks": [task]}
        self.client.get_initiative.return_value = {"board": {"columns": [column]}}
        self.client.create_task.return_value = {"id": "nueva"}
        self.client.edit_task.return_value = {"id": "t"}
        self.client.add_task_comment.return_value = {"id": "comentario"}
        for name, value in [("_prepare", self.client), ("_agent_source", "codex")]:
            mock = patch.object(server, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    async def call(self, name: str, **params: Any) -> None:
        args = {"initiative_id": "b", "sections": SECTIONS, "agent_model": "test", **params}
        await server.mcp._tool_manager.call_tool(name, args, object())

    async def test_tools_advertise_optional_sections(self) -> None:
        tools = await server.mcp.list_tools()
        expected = {
            "create_task", "edit_task", "create_epic", "add_task_comment", "add_task_entry",
            "report_progress", "flag_blocker", "report_verification",
        }
        found = {t.name for t in tools if "sections" in t.input_schema["properties"]}
        self.assertEqual(found, expected)
        for t in tools:
            self.assertNotIn("sections", t.input_schema.get("required", []))

    async def test_story_and_epic_send_only_markdown_to_backend(self) -> None:
        for name, kind in [("create_task", "historia"), ("create_epic", "epic")]:
            extra = {"issue_type": kind} if name == "create_task" else {}
            await self.call(name, title="Exportar", description="Ya disponible.", **extra)
            body = self.client.create_task.await_args.args[1]
            self.assertEqual((body["issue_type"], body["description"]), (kind, TEXT))
            self.assertNotIn("sections", body)

    async def test_partial_edits_require_an_explicit_base_to_replace_text(self) -> None:
        await server.edit_task(object(), "b", "t", title="Nuevo")
        self.assertEqual(self.client.edit_task.await_args.args[2]["description"], "Anterior")
        self.client.edit_task.reset_mock()
        with self.assertRaises(FoundryError):
            await server.edit_task(object(), "b", "t", sections=SECTIONS)
        self.client.edit_task.assert_not_awaited()
        await self.call("edit_task", task_id="t", description="Ya disponible.")
        self.assertEqual(self.client.edit_task.await_args.args[2]["description"], TEXT)

    async def test_comment_entry_and_blocker_keep_their_identity(self) -> None:
        for name, kind, fields in [
            ("add_task_comment", "nota", {"content": "Ya disponible."}),
            ("add_task_entry", "pregunta", {"content": "Ya disponible.", "kind": "pregunta"}),
            ("flag_blocker", "bloqueo", {"reason": "Ya disponible."}),
        ]:
            await self.call(name, task_id="t", **fields)
            args, kwargs = self.client.add_task_comment.await_args
            self.assertEqual(args, ("b", "t", TEXT))
            self.assertEqual(kwargs["entry_kind"], kind)
            self.assertEqual((kwargs["agent_source"], kwargs["agent_model"]), ("codex", "test"))

    async def test_progress_and_verification_keep_their_metadata(self) -> None:
        progress = {"percent": 75, "checklist": ["[x] Emulador", "[ ] Móvil"]}
        await self.call("report_progress", task_id="t", content="Ya disponible.", **progress)
        args, kwargs = self.client.add_task_comment.await_args
        self.assertEqual(args[2], TEXT)
        self.assertEqual(kwargs["meta"], progress)
        verification = {"status": "parcial", "url": "https://example.org/ci"}
        await self.call("report_verification", task_id="t", **verification)
        args, kwargs = self.client.add_task_comment.await_args
        self.assertEqual(args[2], MARKDOWN)
        self.assertEqual(kwargs["meta"], verification)

    async def test_direct_markdown_and_short_messages_are_not_reformatted(self) -> None:
        for message in ("Listo.", "## Contexto\n\n- Uno\n- Dos\n", "  `a &lt; b`"):
            await server.add_task_comment(object(), "b", "t", message)
            self.assertEqual(self.client.add_task_comment.await_args.args[2], message)
            self.assertEqual(server._with_sections(message, []), message)

    async def test_invalid_sections_do_not_create_a_repo_link(self) -> None:
        for tool in (server.report_progress, server.flag_blocker):
            with self.assertRaises(FoundryError):
                await tool(
                    object(), "b", "t", "Texto", repo_url="https://example.org/1", sections={"A": []},
                )
        self.client.link_repo.assert_not_awaited()
        self.client.add_task_comment.assert_not_awaited()

    def test_reject_empty_sections_and_multiline_list_items(self) -> None:
        for fields in [
            {" ": ["a"]}, {"Uno\n## Dos": ["a"]}, {"Cambio": []}, {"Cambio": "  "},
            {"Cambio": ["  "]}, {"Cambio": ["a\n- b"]},
        ]:
            with self.subTest(fields=fields), self.assertRaises(FoundryError):
                server._with_sections("Texto", fields)
