"""FNV-555: `link_notes` no dice que enlazó si el vínculo no llegó a crearse.

Escribía «Ver [[título]]» en la nota de origen y respondía con éxito, aunque el servidor no
resolviera ese [[título]] a la nota destino (un título con corchetes, otra nota con el mismo
nombre, notas de Áreas distintas…). El texto quedaba; el backlink, no. Ahora lo comprueba.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx

from foundry_mcp import server
from foundry_mcp.foundry import FoundryClient, FoundryError

TITULO = "[prueba MCP 0.4.0] Nota desechable 2"


class LinkNotesTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.calls: list[str] = []
        self.written: list[dict[str, Any]] = []
        self.backlinks: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.calls.append(f"{request.method} {request.url.path}")
            if request.method == "PUT":
                self.written.append(json.loads(request.content))
                return httpx.Response(200, json={"blocks_written": 1, "seed_pending": True})
            if request.url.path.endswith("/backlinks"):
                return httpx.Response(200, json=self.backlinks)
            doc = {"id": "n2", "title": TITULO}
            return httpx.Response(200, json={"document": doc, "blocks": []})

        self.client = FoundryClient("https://foundry.example/api/v1")
        await self.client._c.aclose()
        self.client._c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.client.token = "test-token"
        self._patch = patch("foundry_mcp.server._prepare", return_value=self.client)
        self._patch.start()

    async def asyncTearDown(self) -> None:
        self._patch.stop()
        await self.client._c.aclose()

    async def test_si_el_servidor_crea_el_vinculo_responde_con_el_titulo(self) -> None:
        self.backlinks = [{"id": "r1", "document_id": "n1", "kind": "wikilink"}]
        result = await server.link_notes(SimpleNamespace(), "n1", "n2")
        self.assertEqual(result["linked_to"], TITULO)
        self.assertEqual(result["blocks_written"], 1)
        self.assertEqual(self.written, [{"markdown": f"Ver [[{TITULO}]]", "mode": "append"}])
        self.assertEqual(self.calls[-1], "GET /api/v1/documents/n2/backlinks")

    async def test_si_el_vinculo_no_nace_falla_y_dice_que_la_linea_quedo(self) -> None:
        # La destino no recibe nada desde n1: un backlink de OTRA nota, o una mención, no cuenta.
        self.backlinks = [
            {"id": "r1", "document_id": "n9", "kind": "wikilink"},
            {"id": "r2", "document_id": "n1", "kind": "mention"},
        ]
        with self.assertRaises(FoundryError) as err:
            await server.link_notes(SimpleNamespace(), "n1", "n2")
        self.assertIn(f"«Ver [[{TITULO}]]»", str(err.exception))
        self.assertIn("no se creó", str(err.exception))
        self.assertEqual(len(self.written), 1)  # se escribió: el error lo dice para poder quitarla

    async def test_una_nota_no_se_enlaza_consigo_misma_y_no_escribe_nada(self) -> None:
        with self.assertRaises(FoundryError):
            await server.link_notes(SimpleNamespace(), "n1", "n1")
        self.assertEqual(self.calls, [])
