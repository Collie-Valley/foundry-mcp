"""FNV-562: las Novedades desde el MCP: escribirlas, corregirlas, publicarlas y retirarlas.

Lo que no se puede perder por el camino: sin permiso de escritura en «contenido» de la Consola no
se toca nada (ni se le pregunta a nadie), y publicar o retirar lo confirma siempre una persona. Al
revés que en los borrados, un cliente que no sabe preguntar no publica.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

import httpx
from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
from mcp.server.mcpserver import Elicit
from mcp.server.mcpserver.exceptions import ToolError

from foundry_mcp import server
from foundry_mcp.foundry import FoundryClient, FoundryError
from foundry_mcp.server import PublicarForm, RetirarForm

PREGUNTA: Any = SimpleNamespace(client_capabilities=SimpleNamespace(elicitation=SimpleNamespace()))
SI_PUBLICA: Any = AcceptedElicitation(data=PublicarForm(confirmar=True))
SI_RETIRA: Any = AcceptedElicitation(data=RetirarForm(confirmar=True))
CONTENIDO = {"role": "contenido", "sections": [{"section": "contenido", "write": True}]}
SOPORTE = {
    "role": "soporte",
    "sections": [{"section": "contenido", "write": False}, {"section": "usuarios", "write": True}],
}
SIN_CONSOLA = {"detail": "No tienes acceso a la Consola"}
TITULO = "Las notas se abren al momento"
TEXTO = "Abrir una nota larga ya no se queda en blanco: aparece entera, también en el móvil."
CINCO = ("list_novedades", "write_novedad", "edit_novedad", "publish_novedad", "retire_novedad")


def _novedad(
    id_: str,
    status: str = "propuesta",
    *,
    title: str = TITULO,
    body: str = TEXTO,
    tag: str | None = "mejora",
    keys: tuple[str, ...] | list[str] = ("FNV-555",),
) -> dict[str, Any]:
    return {
        "id": id_,
        "slug": f"novedad-{id_}",
        "title": title,
        "body": body,
        "status": status,
        "source": "agente",
        "tag": tag,
        "entregas": [
            {"task_id": f"t-{k}", "key": k, "title": "Una tarjeta", "issue_type": "historia", "tag": tag}
            for k in keys
        ],
        "created_at": "2026-12-12T10:00:00Z",
        "updated_at": "2026-12-12T10:00:00Z",
        "published_at": None if status == "propuesta" else "2026-12-12T21:41:00Z",
        "agent_model": "claude-opus-5-5",
    }


class FakeConsola:
    """La API de la Consola en memoria: responde como el contrato y apunta qué se le pidió."""

    def __init__(self) -> None:
        self.me: tuple[int, dict[str, Any]] = (200, CONTENIDO)
        self.lista_status = 200
        self.configured = True
        self.novedades: dict[str, dict[str, Any]] = {
            "n1": _novedad("n1"),
            "n2": _novedad("n2", "publicada"),
        }
        self.calls: list[tuple[str, str, Any]] = []

    def escrituras(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] != "GET"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path.removeprefix("/api/v1")
        self.calls.append((request.method, path, body))
        if path == "/console/me":
            status, data = self.me
            return httpx.Response(status, json=data if status == 200 else SIN_CONSOLA)
        if path == "/console/novedades" and request.method == "GET":
            if self.lista_status != 200:
                return httpx.Response(self.lista_status, json=SIN_CONSOLA)
            estados = (("proposals", "propuesta"), ("published", "publicada"), ("retired", "retirada"))
            por_estado = {
                grupo: [n for n in self.novedades.values() if n["status"] == estado]
                for grupo, estado in estados
            }
            return httpx.Response(200, json={"configured": self.configured, **por_estado})
        if path == "/console/novedades":  # POST
            nueva = _novedad(
                "n9", title=body["title"], body=body["body"], tag=body["tag"], keys=body["task_keys"]
            )
            self.novedades["n9"] = nueva
            return httpx.Response(201, json=nueva)
        id_, *accion = path.removeprefix("/console/novedades/").split("/")
        novedad = self.novedades[id_]
        if request.method == "PATCH":
            novedad.update(body)
        elif accion == ["publish"]:
            novedad["status"] = "publicada"
        elif accion == ["retire"]:
            novedad["status"] = "retirada"
        return httpx.Response(200, json=novedad)


class NovedadesBase(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.api = FakeConsola()
        self.client = FoundryClient("https://foundry.example/api/v1")
        await self.client._c.aclose()
        self.client._c = httpx.AsyncClient(transport=httpx.MockTransport(self.api.handler))
        self.client.token = "test-token"
        self._patch = patch("foundry_mcp.server._prepare", return_value=self.client)
        self._patch.start()

    async def asyncTearDown(self) -> None:
        self._patch.stop()
        await self.client._c.aclose()


class RegistryTests(TestCase):
    def test_the_group_has_the_five_tools_with_their_titles(self) -> None:
        self.assertEqual(server.TOOLSETS["novedades"], CINCO)
        for name in CINCO:
            self.assertIn(name, server.TITLES)

    def test_only_listing_reads_and_nothing_is_marked_as_a_deletion(self) -> None:
        for name in CINCO:
            tool = server.mcp._tool_manager.get_tool(name)
            assert tool is not None and tool.annotations is not None
            with self.subTest(tool=name):
                self.assertEqual(bool(tool.annotations.read_only_hint), name == "list_novedades")
                self.assertFalse(tool.annotations.destructive_hint)

    def test_publishing_and_retiring_ask_through_a_resolver(self) -> None:
        """Si la pregunta no fuera un resolver, el agente podría rellenar `confirmacion` él solo."""
        for name in ("publish_novedad", "retire_novedad"):
            tool = server.mcp._tool_manager.get_tool(name)
            assert tool is not None
            with self.subTest(tool=name):
                self.assertEqual(set(tool.resolved_params), {"confirmacion"})

    def test_the_agent_is_told_how_to_write_them(self) -> None:
        doc = server.write_novedad.__doc__ or ""
        for regla in ("«Agente IA»", "Una Novedad por clase", "sin claves de tarjeta", "obligatorias"):
            self.assertIn(regla, doc)
        self.assertIn("Novedades", server.mcp.instructions or "")


class PermissionTests(NovedadesBase):
    async def test_without_access_to_the_console_nothing_is_written(self) -> None:
        self.api.me = (403, {})
        intentos = (
            lambda: server.write_novedad(PREGUNTA, TITULO, TEXTO, "mejora", ["FNV-555"]),
            lambda: server.edit_novedad(PREGUNTA, "n1", title="Otro título"),
        )
        for intento in intentos:
            with self.assertRaises(FoundryError) as err:
                await intento()
            self.assertIn("Dueño o Contenido", str(err.exception))
            self.assertIn("No se ha tocado nada", str(err.exception))
        self.assertEqual(self.api.escrituras(), [])

    async def test_a_role_that_does_not_write_contenido_is_stopped_too(self) -> None:
        self.api.me = (200, SOPORTE)
        with self.assertRaises(FoundryError) as err:
            await server.write_novedad(PREGUNTA, TITULO, TEXTO, "mejora", ["FNV-555"])
        self.assertIn("«soporte»", str(err.exception))
        self.assertEqual(self.api.escrituras(), [])

    async def test_nobody_is_asked_to_publish_what_the_account_cannot(self) -> None:
        """El permiso va antes de la pregunta: ni se lee la Novedad ni se abre el diálogo."""
        self.api.me = (403, {})
        for resolver in (server._novedad_a_publicar, server._novedad_a_retirar):
            self.api.calls.clear()
            with self.subTest(resolver=resolver.__name__), self.assertRaises(FoundryError) as err:
                await resolver("n1", PREGUNTA)
            self.assertIn("Dueño o Contenido", str(err.exception))
            self.assertEqual(self.api.calls, [("GET", "/console/me", None)])

    async def test_through_the_sdk_too(self) -> None:
        self.api.me = (200, SOPORTE)
        with self.assertRaises(ToolError) as err:
            await server.mcp.call_tool("publish_novedad", {"novedad_id": "n1"})
        self.assertIn("Dueño o Contenido", str(err.exception))
        self.assertEqual(self.api.escrituras(), [])


class PublishTests(NovedadesBase):
    async def test_a_client_that_cannot_ask_does_not_publish(self) -> None:
        """Por el SDK de verdad, sin nadie a quien preguntar: al revés que un borrado, se para."""
        with self.assertRaises(ToolError) as err:
            await server.mcp.call_tool("publish_novedad", {"novedad_id": "n1"})
        self.assertIn("sigue en «Para publicar»", str(err.exception))
        self.assertIn("Contenido › Novedades", str(err.exception))
        self.assertEqual(self.api.escrituras(), [])

    async def test_the_question_shows_the_title_the_class_and_the_text(self) -> None:
        self.api.novedades["n1"]["body"] = "Una frase que se repite. " * 120  # 3 000 caracteres
        novedad = await server._novedad_a_publicar("n1", PREGUNTA)
        pregunta = await server._confirma_publicar(novedad, PREGUNTA)
        assert isinstance(pregunta, Elicit)
        self.assertIs(pregunta.schema, PublicarForm)
        self.assertTrue(pregunta.message.startswith("¿Publico esta Novedad?"))
        self.assertIn(f"«{TITULO}» · Mejora · cuenta FNV-555", pregunta.message)
        self.assertIn("Una frase que se repite.", pregunta.message)
        self.assertTrue(pregunta.message.endswith("…"))  # recortado, y se nota
        self.assertLess(len(pregunta.message), 900)

    async def test_saying_yes_publishes(self) -> None:
        resultado = await server.publish_novedad(PREGUNTA, "n1", SI_PUBLICA)
        self.assertEqual(self.api.escrituras(), [("POST", "/console/novedades/n1/publish", None)])
        self.assertEqual(resultado["status"], "publicada")
        self.assertIn("retire_novedad", resultado["nota"])

    async def test_anything_but_yes_does_not_publish(self) -> None:
        respuestas: tuple[Any, ...] = (
            CancelledElicitation(),
            DeclinedElicitation(),
            AcceptedElicitation(data=PublicarForm(confirmar=False)),
        )
        for respuesta in respuestas:
            with self.subTest(respuesta=respuesta.action), self.assertRaises(FoundryError) as err:
                await server.publish_novedad(PREGUNTA, "n1", respuesta)
            self.assertIn("sigue en «Para publicar»", str(err.exception))
        self.assertEqual(self.api.escrituras(), [])

    async def test_what_cannot_be_published_is_not_asked(self) -> None:
        self.api.novedades["n3"] = _novedad("n3", keys=[])  # de una persona: no cuenta tarjetas
        with self.assertRaises(FoundryError) as ya:
            await server._novedad_a_publicar("n2", PREGUNTA)
        self.assertIn("ya está publicada", str(ya.exception))
        with self.assertRaises(FoundryError) as persona:
            await server._novedad_a_publicar("n3", PREGUNTA)
        self.assertIn("desde la Consola", str(persona.exception))
        with self.assertRaises(FoundryError) as no_existe:
            await server._novedad_a_publicar("n404", PREGUNTA)
        self.assertIn("list_novedades", str(no_existe.exception))


class RetireTests(NovedadesBase):
    async def test_a_client_that_cannot_ask_does_not_retire(self) -> None:
        with self.assertRaises(ToolError) as err:
            await server.mcp.call_tool("retire_novedad", {"novedad_id": "n2"})
        self.assertIn("sigue publicada", str(err.exception))
        self.assertEqual(self.api.escrituras(), [])

    async def test_the_question_says_which_one_and_yes_retires_it(self) -> None:
        novedad = await server._novedad_a_retirar("n2", PREGUNTA)
        pregunta = await server._confirma_retirar(novedad, PREGUNTA)
        assert isinstance(pregunta, Elicit)
        self.assertIs(pregunta.schema, RetirarForm)
        self.assertIn(f"«{TITULO}» · Mejora · publicada el 2026-12-12", pregunta.message)
        self.assertIn("no se borra", pregunta.message)
        resultado = await server.retire_novedad(PREGUNTA, "n2", SI_RETIRA)
        self.assertEqual(self.api.escrituras(), [("POST", "/console/novedades/n2/retire", None)])
        self.assertEqual(resultado["status"], "retirada")

    async def test_saying_no_does_not_retire(self) -> None:
        sin_marcar: Any = AcceptedElicitation(data=RetirarForm(confirmar=False))
        with self.assertRaises(FoundryError) as err:
            await server.retire_novedad(PREGUNTA, "n2", sin_marcar)
        self.assertIn("sigue publicada", str(err.exception))
        self.assertEqual(self.api.escrituras(), [])

    async def test_only_what_is_published_is_retired(self) -> None:
        with self.assertRaises(FoundryError) as err:
            await server._novedad_a_retirar("n1", PREGUNTA)
        self.assertIn("en «Para publicar»", str(err.exception))


class WriteTests(NovedadesBase):
    async def test_it_stays_to_publish_and_says_so(self) -> None:
        resultado = await server.write_novedad(
            PREGUNTA, f"  {TITULO} ", TEXTO, "Mejora", [" fnv-555", "FNV-555", "FNV-556"]
        )
        self.assertEqual(
            self.api.escrituras(),
            [
                (
                    "POST",
                    "/console/novedades",
                    {"title": TITULO, "body": TEXTO, "tag": "mejora", "task_keys": ["FNV-555", "FNV-556"]},
                )
            ],
        )
        self.assertEqual(resultado["status"], "propuesta")
        self.assertEqual(resultado["task_keys"], ["FNV-555", "FNV-556"])
        self.assertIn("aún no la ve nadie", resultado["nota"])
        self.assertIn("publish_novedad", resultado["nota"])
        self.assertNotIn("body", resultado)  # ya lo tiene quien la escribió

    async def test_without_cards_or_with_a_wrong_class_nothing_is_written(self) -> None:
        for task_keys, tag, motivo in ((["  "], "mejora", "task_keys"), (["FNV-555"], "novedad", "tag")):
            with self.subTest(motivo=motivo), self.assertRaises(FoundryError) as err:
                await server.write_novedad(PREGUNTA, TITULO, TEXTO, tag, task_keys)
            self.assertIn(motivo, str(err.exception))
        self.assertEqual(self.api.escrituras(), [])

    async def test_html_entities_are_saved_as_characters(self) -> None:
        resultado = await server.write_novedad(PREGUNTA, TITULO, "Antes &lt;nada&gt;", "arreglo", ["FNV-1"])
        self.assertEqual(self.api.escrituras()[0][2]["body"], "Antes <nada>")
        self.assertEqual(resultado["aviso"], server.ENTITY_WARNING)


class EditTests(NovedadesBase):
    def _patch_enviado(self) -> Any:
        patches = [body for method, _, body in self.api.calls if method == "PATCH"]
        self.assertEqual(len(patches), 1)
        return patches[0]

    async def test_not_passing_the_class_leaves_it_alone(self) -> None:
        await server.edit_novedad(PREGUNTA, "n1", title="Otro título")
        self.assertEqual(self._patch_enviado(), {"title": "Otro título"})  # sin `tag`: se queda
        self.assertEqual(self.api.novedades["n1"]["tag"], "mejora")

    async def test_an_empty_class_removes_it(self) -> None:
        resultado = await server.edit_novedad(PREGUNTA, "n1", tag="")
        self.assertEqual(self._patch_enviado(), {"tag": None})
        self.assertIsNone(resultado["tag"])

    async def test_a_class_sets_it(self) -> None:
        await server.edit_novedad(PREGUNTA, "n1", tag="Arreglo")
        self.assertEqual(self._patch_enviado(), {"tag": "arreglo"})

    async def test_nothing_to_change_is_an_error(self) -> None:
        with self.assertRaises(FoundryError):
            await server.edit_novedad(PREGUNTA, "n1")
        self.assertEqual(self.api.escrituras(), [])

    async def test_editing_a_published_one_says_everyone_sees_it(self) -> None:
        resultado = await server.edit_novedad(PREGUNTA, "n2", body="Ahora con más detalle.")
        self.assertIn("ya lo ven todos", resultado["nota"])


class ListTests(NovedadesBase):
    async def test_it_sums_up_without_the_whole_text(self) -> None:
        self.api.novedades["n1"]["body"] = "Línea larga.\n\n" * 200
        resultado = await server.list_novedades(PREGUNTA)
        self.assertTrue(resultado["configured"])
        self.assertNotIn("aviso", resultado)
        self.assertEqual([n["id"] for n in resultado["para_publicar"]], ["n1"])
        self.assertEqual([n["id"] for n in resultado["publicadas"]], ["n2"])
        self.assertEqual(resultado["retiradas"], [])
        resumen = resultado["para_publicar"][0]
        self.assertNotIn("body", resumen)
        self.assertEqual(resumen["task_keys"], ["FNV-555"])
        self.assertLessEqual(len(resumen["extracto"]), server._EXTRACTO + 2)
        self.assertNotIn("\n", resumen["extracto"])  # una línea

    async def test_it_says_when_foundry_is_not_configured(self) -> None:
        self.api.configured = False
        resultado = await server.list_novedades(PREGUNTA)
        self.assertFalse(resultado["configured"])
        self.assertIn("Área del proyecto", resultado["aviso"])

    async def test_a_403_is_told_as_the_console_it_is(self) -> None:
        self.api.lista_status = 403
        with self.assertRaises(FoundryError) as err:
            await server.list_novedades(PREGUNTA)
        self.assertIn("Consola", str(err.exception))
        self.assertNotIn("observador", str(err.exception))  # no es un rol de Área
