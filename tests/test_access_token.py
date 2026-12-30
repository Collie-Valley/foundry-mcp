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


def _jwt(dentro_de: float, sub: str = "ana") -> str:
    cuerpo = base64.urlsafe_b64encode(json.dumps({"sub": sub, "exp": time.time() + dentro_de}).encode())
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
            patch("foundry_mcp.server._token_suelto", None),
            patch("foundry_mcp.server._keyring_get", return_value=llavero),
            patch("foundry_mcp.server._keyring_set"),
            patch("foundry_mcp.server._keyring_clear"),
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
            lambda r: httpx.Response(401 if TOKEN in r.headers["Authorization"] else 200, json={"id": "u"})
        )
        self._entorno(client, llavero=TOKEN)
        self.ctx.elicit.return_value = SimpleNamespace(action="accept", data=LoginForm(token="nuevo"))
        await server._prepare(self.ctx).me()
        # El pegado se comprueba antes de usarlo, y por eso sale dos veces.
        self.assertEqual(self.vistos, [TOKEN, "nuevo", "nuevo"])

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

    # ── FV-21 ──
    def _guardados(self) -> list[str]:
        """Lo que se manda al gestor de credenciales."""
        guardados: list[str] = []
        parche = patch("foundry_mcp.server._keyring_set", side_effect=guardados.append)
        parche.start()
        self.addCleanup(parche.stop)
        return guardados

    async def _login(self, **campos: Any) -> str:
        return await server.login(self.ctx, SimpleNamespace(action="accept", data=LoginForm(**campos)))  # type: ignore[arg-type]

    async def test_a_badly_copied_token_is_not_shown_nor_sent(self) -> None:
        partido = "fdy_primera-mitad\nsegunda-mitad"
        client = self._cliente(lambda r: httpx.Response(200, json={}))
        self._entorno(client)
        guardados = self._guardados()
        for malo in (partido, "fdy_primera-mitad segunda-mitad", "fdy_primera-mitad-ñ"):
            with self.assertRaises(FoundryError) as err:
                await self._login(token=malo, remember=True)
            self.assertIn("mal copiado", str(err.exception))
            self.assertNotIn("mitad", str(err.exception))
        self.assertEqual((self.vistos, guardados), ([], []))
        client.token = partido  # el que venga de FOUNDRY_TOKEN o del llavero, igual
        with self.assertRaises(FoundryError) as err:
            await client.me()
        self.assertNotIn("mitad", str(err.exception))

    async def test_a_request_that_cannot_be_built_does_not_quote_its_headers(self) -> None:
        def revienta(_: httpx.Request) -> httpx.Response:
            raise httpx.LocalProtocolError(f"Illegal header value b'Bearer {TOKEN}'")

        client = self._cliente(revienta)
        client.token = TOKEN
        with self.assertRaises(FoundryError) as err:
            await client.me()
        self.assertNotIn(TOKEN, str(err.exception))
        # Tampoco por la cadena de excepciones, que alguien podría registrar.
        self.assertEqual((err.exception.__cause__, err.exception.__context__), (None, None))

    async def test_a_dead_pasted_token_is_neither_remembered_nor_used(self) -> None:
        """Con otra sesión recordada, `login` decía «Sesión iniciada» con la otra."""
        buena = _jwt(3600)
        client = self._cliente(
            lambda r: httpx.Response(401 if TOKEN in r.headers["Authorization"] else 200, json={})
        )
        self._entorno(client, llavero=buena)
        guardados = self._guardados()
        client.token = buena
        with self.assertRaises(FoundryError) as err:
            await self._login(token=TOKEN, remember=True)
        self.assertIn("no acepta ese token", str(err.exception))
        self.assertEqual((self.vistos, guardados, client.token), ([TOKEN], [], buena))

    async def test_only_foundry_can_say_that_a_token_is_good(self) -> None:
        """Una redirección o la página de un intermediario no confirman nada."""
        for respuesta in (
            httpx.Response(302, headers={"Location": "/login"}),
            httpx.Response(200, html="<h1>Entra en la red del hotel</h1>"),
            httpx.Response(200, json={}),
            httpx.Response(503, json={"detail": "vuelve luego"}),
        ):
            client = self._cliente(lambda r, respuesta=respuesta: respuesta)  # type: ignore[misc]
            self._entorno(client)
            guardados = self._guardados()
            client.token = "el-de-antes"
            with self.assertRaises(FoundryError):
                await self._login(token=TOKEN, remember=True)
            self.assertEqual((guardados, client.token), ([], "el-de-antes"))

    async def test_login_asks_once_so_nothing_can_change_in_between(self) -> None:
        client = self._cliente(lambda r: httpx.Response(200, json={"id": "u", "display_name": "Ana"}))
        self._entorno(client)
        self._guardados()
        await self._login(token=TOKEN, remember=True)
        self.assertEqual(self.vistos, [TOKEN])

    async def test_logout_forgets_the_pasted_token_too(self) -> None:
        client = self._cliente(lambda r: httpx.Response(200, json={"id": "u"}))
        self._entorno(client)
        await self._login(token=TOKEN)
        self.assertEqual(server._token_suelto, TOKEN)
        await server.logout()
        self.assertEqual((client.token, server._token_suelto), (None, None))

    async def test_a_late_rejection_does_not_replace_the_session_just_opened(self) -> None:
        """Una llamada salió con el token; mientras esperaba, alguien entró con otra cuenta. El 401 es
        del token: antes se reautenticaba por la sesión nueva y se acababa en la recordada."""
        for usado, nueva in (
            (TOKEN, _jwt(3600)),
            (TOKEN, "fdy_de-otra-cuenta"),
            (_jwt(-10), _jwt(3600, sub="berta")),
            (_jwt(-10), "fdy_de-otra-cuenta"),
        ):
            with self.subTest(usado=usado[:4], nueva=nueva[:4]):
                self.vistos.clear()
                await self._rechazo_tardio(usado, nueva, recordada=_jwt(7200))

    async def _rechazo_tardio(self, usado: str, nueva: str, recordada: str) -> None:
        def responde(r: httpx.Request) -> httpx.Response:
            if usado in r.headers["Authorization"]:
                client.token = nueva  # el `login` de la otra llamada, justo ahora
                server._token_suelto = None
                return httpx.Response(401, json={})
            return httpx.Response(200, json={"id": "u"})

        client = self._cliente(responde)
        self._entorno(client, llavero=recordada)
        # Lo que se pidió con una sesión no se repite con la de otra cuenta: puede poder más.
        client.token = usado
        with self.assertRaises(FoundryError) as err:
            await client.me()
        self.assertIn("No se ha hecho", str(err.exception))
        self.assertEqual((self.vistos, client.token), ([usado], nueva))
        self.ctx.elicit.assert_not_awaited()

    async def test_two_calls_with_an_expired_session_share_the_renewed_one(self) -> None:
        caducada, nueva, otra = _jwt(-10), _jwt(3600), _jwt(7200)

        def responde(r: httpx.Request) -> httpx.Response:
            if caducada in r.headers["Authorization"]:
                client.token = nueva  # la otra llamada acaba de renovarla
                return httpx.Response(401, json={})
            return httpx.Response(200, json={"id": "u"})

        client = self._cliente(responde)
        self._entorno(client, llavero=otra)
        client.token = caducada
        await client.me()
        self.assertEqual((self.vistos, client.token), ([caducada, nueva], nueva))

    async def test_a_good_pasted_token_is_remembered_only_if_asked(self) -> None:
        client = self._cliente(
            lambda r: httpx.Response(200, json={"id": "u", "display_name": "Ana", "email": "a@b.c"})
        )
        self._entorno(client)
        guardados = self._guardados()
        self.assertIn("Ana", await self._login(token=TOKEN))
        self.assertEqual(guardados, [])
        await self._login(token=f"  {TOKEN}\n", remember=True)  # lo de los bordes se recorta
        self.assertEqual((guardados, client.token), ([TOKEN], TOKEN))

    async def test_revoking_a_pasted_token_does_not_fall_back_to_the_remembered_session(self) -> None:
        """La sesión recordada puede más que el token (acepta propuestas): no se cambia sin decirlo."""
        revocado = False
        recordada = _jwt(3600)
        client = self._cliente(
            lambda r: httpx.Response(
                401 if revocado and TOKEN in r.headers["Authorization"] else 200, json={"id": "u"}
            )
        )
        self._entorno(client, llavero=recordada)
        await self._login(token=TOKEN)
        revocado = True
        self.ctx.elicit.return_value = SimpleNamespace(action="cancel", data=None)
        with self.assertRaises(FoundryError):
            await server._prepare(self.ctx).me()
        self.assertIn("se revocó o caducó", self.ctx.elicit.await_args.kwargs["message"])
        self.ctx.protocol_version = "2026-07-28"  # aquí no puede preguntar: lo dice y manda a `login`
        with self.assertRaises(FoundryError) as err:
            await server._prepare(self.ctx).me()
        self.assertIn("se revocó o caducó", str(err.exception))
        self.assertIn("`login`", str(err.exception))
        with patch.dict(os.environ, {"FOUNDRY_TOKEN": recordada}), self.assertRaises(FoundryError):
            await server._prepare(self.ctx).me()  # tampoco a la del entorno
        self.assertNotIn(recordada, self.vistos)

    async def test_the_session_is_never_renewed_as_another_person(self) -> None:
        """Ni con la recordada, ni con la del entorno: pregunta."""
        ana, berta = _jwt(-10), _jwt(3600, sub="berta")
        for entorno, llavero in ((berta, None), ("", berta)):
            with self.subTest(entorno=bool(entorno)):
                self.vistos.clear()
                client = self._cliente(lambda r: httpx.Response(401, json={}))
                self._entorno(client, token=entorno, llavero=llavero)
                client.token = ana
                self.ctx.elicit.return_value = SimpleNamespace(action="cancel", data=None)
                with self.assertRaises(FoundryError):
                    await server._prepare(self.ctx).me()
                self.assertEqual(self.vistos, [ana])

    async def test_a_remembered_token_still_follows_what_another_window_remembered(self) -> None:
        """Si se marcó «recordar», manda lo que haya en el gestor de credenciales (FNV-134)."""
        revocado = False
        client = self._cliente(
            lambda r: httpx.Response(
                401 if revocado and TOKEN in r.headers["Authorization"] else 200, json={"id": "u"}
            )
        )
        renovada = _jwt(3600)
        self._entorno(client, llavero=renovada)
        self._guardados()
        await self._login(token=TOKEN, remember=True)
        revocado = True
        await server._prepare(self.ctx).me()
        self.assertEqual(self.vistos[-1], renovada)
        self.ctx.elicit.assert_not_awaited()

    async def test_what_a_token_cannot_do_is_told_as_such(self) -> None:
        cuerpo: dict[str, Any] = {}
        client = self._cliente(lambda r: httpx.Response(403, json=cuerpo))
        self._entorno(client, token=TOKEN)
        # Lo dice el servidor, en el idioma de la cuenta.
        for motivo in (
            "Con un token de acceso no se puede: entra con tu cuenta",
            "You can't do this with an access token: sign in with your account",
            "Com um token de acesso não dá: entre com a sua conta",
        ):
            cuerpo = {"detail": motivo}
            with self.assertRaises(FoundryError) as err:
                await server._prepare(self.ctx).me()
            self.assertIn(motivo, str(err.exception))
            self.assertIn("una persona", str(err.exception))
            self.assertNotIn("observador", str(err.exception))
        # Un 403 por el rol se sigue contando igual, también con un token.
        cuerpo = {"error": {"message": "El rol observador no puede modificar el tablero"}}
        with self.assertRaises(FoundryError) as err:
            await client.me()
        self.assertIn("no es miembro", str(err.exception))


if __name__ == "__main__":
    import unittest

    unittest.main()
