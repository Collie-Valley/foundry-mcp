"""FV-10: entrar con un token de acceso (`fdy_…`) de Tu cuenta, sin el diálogo de login."""

from __future__ import annotations

import base64
import json
import os
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import httpx

from foundry_mcp import server
from foundry_mcp.foundry import FoundryClient, FoundryError
from foundry_mcp.server import LoginForm

SIN_CREDENCIALES = {"FOUNDRY_TOKEN": "", "FOUNDRY_EMAIL": "", "FOUNDRY_PASSWORD": ""}
TOKEN = "fdy_un-token-de-prueba-abcd"


def _jwt(dentro_de: float) -> str:
    cuerpo = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + dentro_de}).encode())
    return f"x.{cuerpo.decode().rstrip('=')}.y"


class TokenAliveTests(TestCase):
    def test_an_access_token_is_left_to_the_backend(self) -> None:
        self.assertTrue(server._token_alive(TOKEN))

    def test_a_jwt_is_still_judged_by_its_expiry(self) -> None:
        self.assertTrue(server._token_alive(_jwt(3600)))
        self.assertFalse(server._token_alive(_jwt(-10)))
        self.assertFalse(server._token_alive("cualquier cosa"))


class AccessTokenTests(IsolatedAsyncioTestCase):
    """El recorrido entero contra un Foundry de mentira que dice qué tokens vio."""

    def setUp(self) -> None:
        self.vistos: list[str] = []
        self.ctx: Any = SimpleNamespace(protocol_version="2025-11-25", elicit=AsyncMock())

    def _cliente(self, responde: Callable[[httpx.Request], httpx.Response]) -> FoundryClient:
        def handler(request: httpx.Request) -> httpx.Response:
            self.vistos.append(request.headers["Authorization"].removeprefix("Bearer "))
            return responde(request)

        client = FoundryClient("https://foundry.test/api/v1")
        client._c = httpx.AsyncClient(
            base_url="https://foundry.test/api/v1", transport=httpx.MockTransport(handler)
        )
        client.reauth = lambda: server._reauth(self.ctx)
        return client

    def _entorno(self, client: FoundryClient, *, token: str = "", llavero: str | None = None) -> None:
        for parche in (
            patch.dict(os.environ, {**SIN_CREDENCIALES, "FOUNDRY_TOKEN": token}),
            patch("foundry_mcp.server._client", client),
            patch("foundry_mcp.server._keyring_get", return_value=llavero),
            patch("foundry_mcp.server._agent_source", return_value="codex"),
        ):
            parche.start()
            self.addCleanup(parche.stop)

    async def test_the_one_in_the_environment_wins_over_the_remembered_one(self) -> None:
        client = self._cliente(lambda r: httpx.Response(200, json={"id": "u"}))
        self._entorno(client, token=TOKEN, llavero=_jwt(3600))
        await server._prepare(self.ctx).me()
        self.assertEqual(self.vistos, [TOKEN])
        self.ctx.elicit.assert_not_awaited()

    async def test_the_remembered_one_gets_in_without_the_dialog(self) -> None:
        """Otra ventana lo guardó mientras esta seguía con una sesión que ya caducó."""
        client = self._cliente(
            lambda r: httpx.Response(200 if TOKEN in r.headers["Authorization"] else 401, json={})
        )
        self._entorno(client, llavero=TOKEN)
        client.token = _jwt(-10)
        await server._prepare(self.ctx).me()
        self.assertEqual(self.vistos[-1], TOKEN)
        self.ctx.elicit.assert_not_awaited()

    async def test_a_dead_one_in_the_environment_says_what_to_do(self) -> None:
        client = self._cliente(lambda r: httpx.Response(401, json={"detail": "Token inválido"}))
        self._entorno(client, token=TOKEN)
        with self.assertRaises(FoundryError) as err:
            await server._prepare(self.ctx).me()
        self.assertIn("Tokens de acceso", str(err.exception))
        self.assertEqual(self.vistos, [TOKEN])  # con el mismo no se insiste

    async def test_a_dead_remembered_one_opens_the_dialog(self) -> None:
        client = self._cliente(
            lambda r: httpx.Response(401 if TOKEN in r.headers["Authorization"] else 200, json={})
        )
        self._entorno(client, llavero=TOKEN)
        self.ctx.elicit.return_value = SimpleNamespace(action="accept", data=LoginForm(token="nuevo"))
        await server._prepare(self.ctx).me()
        self.assertEqual(self.vistos, [TOKEN, "nuevo"])

    async def test_the_console_says_it_needs_the_session(self) -> None:
        client = self._cliente(lambda r: httpx.Response(403, json={"detail": "no"}))
        self._entorno(client, token=TOKEN)
        for llamada in (
            lambda: server.list_novedades(self.ctx),
            lambda: server._exigir_contenido(server._prepare(self.ctx)),
        ):
            with self.assertRaises(FoundryError) as err:
                await llamada()
            self.assertIn("token de acceso", str(err.exception))
            self.assertIn("`login`", str(err.exception))
        # Un 403 de otra cosa sigue contándose como lo que es.
        with self.assertRaises(FoundryError) as otro:
            await client.me()
        self.assertNotIn("Novedades", str(otro.exception))


if __name__ == "__main__":
    import unittest

    unittest.main()
