"""FNV-494: `read_task_attachment` sigue el `302` a la URL firmada sin llevarse la sesión.

Con el ADR-0021 de Foundry, bajar un adjunto del almacén de objetos responde `302` a una URL firmada
que dura 5 minutos: de R2 (otro origen) o, con el almacén local, una ruta del propio backend. httpx
no sigue redirecciones por omisión, y el MCP leía el cuerpo vacío del `302`: «0 bytes, no es una
imagen ni texto legible». Los adjuntos de antes, aún sin migrar, siguen llegando con sus bytes.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx

from foundry_mcp import server
from foundry_mcp.foundry import FoundryClient, FoundryError, set_agent_identity

BASE = "https://foundry.example/api/v1"
RUTA = "/api/v1/initiatives/ini/tasks/t1/attachments/a1"
R2 = "https://cuenta.r2.cloudflarestorage.com/foundry-archivos/s1/f1"
FIRMA = "X-Amz-Signature=firma-secreta"
CADUCADA = (
    '<?xml version="1.0" encoding="UTF-8"?><Error><Code>AccessDenied</Code>'
    "<Message>Request has expired</Message></Error>"
)


class AttachmentDownloadTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, httpx.Response] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.routes.get(str(request.url), httpx.Response(404, json={"detail": "No existe"}))

        self.client = FoundryClient(BASE)
        await self.client._c.aclose()
        self.client._c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.client.token = "token-de-foundry"

    async def asyncTearDown(self) -> None:
        set_agent_identity(None, None)
        await self.client._c.aclose()

    def _redirect(self, location: str) -> None:
        """Lo que responde Foundry por un adjunto del almacén de objetos."""
        self.routes[f"https://foundry.example{RUTA}"] = httpx.Response(
            302, headers={"Location": location, "Cache-Control": "no-store"}
        )

    async def _read(self) -> tuple[bytes, str, str]:
        return await self.client.read_task_attachment("ini", "t1", "a1")

    def _assert_without_session(self, request: httpx.Request) -> None:
        self.assertNotIn("authorization", request.headers)
        self.assertEqual([h for h in request.headers if h.lower().startswith("x-foundry")], [])

    async def test_a_redirect_to_r2_is_followed_without_the_foundry_session(self) -> None:
        set_agent_identity("claude-code", "claude-opus")
        self._redirect(f"{R2}?{FIRMA}")
        self.routes[f"{R2}?{FIRMA}"] = httpx.Response(
            200,
            content=b"\x89PNG datos",
            headers={
                "Content-Type": "image/png",
                "Content-Disposition": "inline; filename=\"captura.png\"; filename*=UTF-8''captura.png",
            },
        )
        data, content_type, filename = await self._read()
        self.assertEqual((data, content_type, filename), (b"\x89PNG datos", "image/png", "captura.png"))
        foundry, almacen = self.requests
        # A Foundry, con la sesión y la identidad del agente, como cualquier otra llamada.
        self.assertEqual(foundry.headers["authorization"], "Bearer token-de-foundry")
        self.assertEqual(foundry.headers["x-foundry-agent-source"], "claude-code")
        # A R2, nada de eso: R2 rechaza dos firmas a la vez, y el token no sale de Foundry.
        self.assertEqual(almacen.url.host, "cuenta.r2.cloudflarestorage.com")
        self._assert_without_session(almacen)

    async def test_a_local_signed_path_resolves_against_foundry_not_the_api_base(self) -> None:
        """El almacén local da una ruta (`/api/v1/files/_local/…`), no una dirección completa."""
        self._redirect("/api/v1/files/_local/tok.firma")
        self.routes["https://foundry.example/api/v1/files/_local/tok.firma"] = httpx.Response(
            200,
            content="# Acta\n\nCon tildes: reunión.".encode(),
            headers={
                "Content-Type": "text/markdown; charset=utf-8",
                "Content-Disposition": "attachment; filename=\"acta.md\"; filename*=UTF-8''acta.md",
            },
        )
        data, content_type, filename = await self._read()
        self.assertEqual(data.decode(), "# Acta\n\nCon tildes: reunión.")
        self.assertEqual((content_type, filename), ("text/markdown", "acta.md"))
        _, almacen = self.requests
        self.assertEqual(str(almacen.url), "https://foundry.example/api/v1/files/_local/tok.firma")
        # La URL firmada ya lleva su permiso: tampoco aquí hace falta la sesión.
        self._assert_without_session(almacen)

    async def test_an_old_attachment_still_comes_with_its_bytes(self) -> None:
        """Un adjunto de antes, sin migrar: un `200` con los bytes y ninguna petición más."""
        self.routes[f"https://foundry.example{RUTA}"] = httpx.Response(
            200,
            content=b"hola",
            headers={
                "Content-Type": "text/plain",
                "Content-Disposition": 'attachment; filename="nota.txt"',
            },
        )
        self.assertEqual(await self._read(), (b"hola", "text/plain", "nota.txt"))
        self.assertEqual(len(self.requests), 1)

    async def test_an_expired_r2_url_says_so_instead_of_returning_nothing(self) -> None:
        self._redirect(f"{R2}?{FIRMA}")
        self.routes[f"{R2}?{FIRMA}"] = httpx.Response(
            403, text=CADUCADA, headers={"Content-Type": "application/xml"}
        )
        with self.assertRaises(FoundryError) as caso:
            await self._read()
        mensaje = str(caso.exception)
        self.assertIn("403", mensaje)
        self.assertIn("Request has expired", mensaje)  # el motivo de R2, sacado del XML
        self.assertIn("caducó", mensaje)
        self.assertIn("read_task_attachment", mensaje)  # qué hacer: pedir otra
        self.assertNotIn("rol", mensaje)  # no es un permiso de Foundry
        self.assertNotIn("firma-secreta", mensaje)  # la URL firmada es una credencial

    async def test_an_expired_local_url_gives_the_backend_reason(self) -> None:
        self._redirect("/api/v1/files/_local/tok.firma")
        self.routes["https://foundry.example/api/v1/files/_local/tok.firma"] = httpx.Response(
            403, json={"detail": "La URL no vale o ya caducó"}
        )
        with self.assertRaises(FoundryError) as caso:
            await self._read()
        self.assertIn("La URL no vale o ya caducó", str(caso.exception))
        self.assertNotIn("tok.firma", str(caso.exception))

    async def test_a_redirect_without_location_is_an_error_not_an_empty_file(self) -> None:
        self.routes[f"https://foundry.example{RUTA}"] = httpx.Response(302)
        with self.assertRaises(FoundryError) as caso:
            await self._read()
        self.assertIn("Location", str(caso.exception))

    async def test_the_tool_shows_the_text_not_an_empty_binary(self) -> None:
        """El síntoma que vio el usuario: «0 bytes, no es una imagen ni texto legible»."""
        self._redirect("/api/v1/files/_local/tok.firma")
        self.routes["https://foundry.example/api/v1/files/_local/tok.firma"] = httpx.Response(
            200,
            content=b"contenido del informe",
            headers={
                "Content-Type": "text/plain",
                "Content-Disposition": 'attachment; filename="informe.txt"',
            },
        )
        with patch("foundry_mcp.server._prepare", return_value=self.client):
            resultado = await server.read_task_attachment(SimpleNamespace(), "ini", "t1", "a1")
        assert isinstance(resultado, str)
        self.assertIn('Adjunto "informe.txt" (text/plain, 21 bytes)', resultado)
        self.assertIn("contenido del informe", resultado)
