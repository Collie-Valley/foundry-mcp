"""Un commit citado dos veces en la misma tarjeta no puede tumbar el aporte que lo cita.

Salió cerrando FNV-317: una decisión enlazó el commit y el avance que la contaba, con la misma URL,
falló entero con «400: Esa URL ya está vinculada a la tarjeta». El avance era lo que importaba.
"""

from __future__ import annotations

from typing import Any
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from foundry_mcp import server
from foundry_mcp.foundry import FoundryClient

URL = "https://github.com/acme/repo/commit/5cb22aa"


def _cliente(ya_enlazado: bool) -> AsyncMock:
    client = AsyncMock(spec=FoundryClient)
    existentes = [{"id": "rl1", "url": URL, "kind": "commit"}] if ya_enlazado else []
    client.list_repo_links.return_value = existentes
    client.link_repo.return_value = [{"id": "rl1", "url": URL, "kind": "commit"}]
    client.add_task_comment.return_value = {"id": "c1"}
    client.add_task_decision.return_value = {"id": "d1"}
    return client


class RepeatedRepoLinkTests(IsolatedAsyncioTestCase):
    async def _progreso(self, client: AsyncMock) -> Any:
        with (
            patch("foundry_mcp.server._prepare", return_value=client),
            patch("foundry_mcp.server._agent_source", return_value="codex"),
        ):
            return await server.report_progress(
                object(),  # type: ignore[arg-type]
                "ini",
                "t1",
                "avance",
                repo_url=URL,
            )

    async def test_progress_with_an_already_linked_commit_is_still_recorded(self) -> None:
        client = _cliente(ya_enlazado=True)
        self.assertEqual(await self._progreso(client), {"id": "c1"})
        client.link_repo.assert_not_awaited()  # no se repite el enlace que daría 400
        meta = client.add_task_comment.await_args.kwargs["meta"]
        self.assertEqual(meta["repo_url"], URL)  # la entrada sigue enseñando su commit

    async def test_a_new_commit_is_linked_once(self) -> None:
        client = _cliente(ya_enlazado=False)
        await self._progreso(client)
        client.link_repo.assert_awaited_once_with("ini", "t1", URL, "commit", "")

    async def test_a_decision_reuses_the_existing_link(self) -> None:
        client = _cliente(ya_enlazado=True)
        with patch("foundry_mcp.server._prepare", return_value=client):
            await server.record_decision(
                object(),  # type: ignore[arg-type]
                "ini",
                "t1",
                "Elegí A",
                repo_url=URL,
            )
        client.link_repo.assert_not_awaited()
        self.assertEqual(client.add_task_decision.await_args.kwargs["repo_link_id"], "rl1")

    async def test_linking_twice_with_the_tool_is_harmless(self) -> None:
        client = _cliente(ya_enlazado=True)
        with patch("foundry_mcp.server._prepare", return_value=client):
            links = await server.link_repo(object(), "ini", "t1", URL, "commit")  # type: ignore[arg-type]
        client.link_repo.assert_not_awaited()
        self.assertEqual([lk["url"] for lk in links], [URL])


CON_CLAVE = "HTTPS://ana:clave-inventada@github.com/acme/repo/commit/5cb22aa"


class CredentialsInRepoUrlTests(IsolatedAsyncioTestCase):
    """FV-21: Foundry guarda la dirección sin la clave (FV-20). Si aquí se comparaba con ella, el
    segundo avance con la misma dirección se perdía; y la clave no tiene por qué salir del equipo."""

    def setUp(self) -> None:
        self.client = _cliente(ya_enlazado=True)
        for parche in (
            patch("foundry_mcp.server._prepare", return_value=self.client),
            patch("foundry_mcp.server._agent_source", return_value="codex"),
        ):
            parche.start()
            self.addCleanup(parche.stop)
        self.ctx: Any = object()

    def test_only_the_credentials_go_away(self) -> None:
        for escrita, limpia in (
            (CON_CLAVE, URL),
            ("https://clave-inventada@github.com/x/y", "https://github.com/x/y"),
            ("https://ana:cl@ve@github.com/x/y", "https://github.com/x/y"),
            ("ssh://git:clave@gitlab.com:2222/x/y", "ssh://git@gitlab.com:2222/x/y"),
            ("ssh://git@github.com:x/y.git", "ssh://git@github.com:x/y.git"),
            ("git@github.com:x/y.git", "git@github.com:x/y.git"),
            ("https://github.com/x/y/tree/paquete@1.0", "https://github.com/x/y/tree/paquete@1.0"),
            ("D:/local", "D:/local"),
            ("https://ana:cla/ve@github.com/x/y", "https://github.com/x/y"),
            ("https://ana:7abc#d@f@github.com/x/y", "https://github.com/x/y"),
            ("git+https://ana:clave@github.com/x/y", "git+https://github.com/x/y"),
            ("https://[2001:db8::1]/x/tree/p@1", "https://[2001:db8::1]/x/tree/p@1"),
            ("https://ci.pe falló: avisar a ana@pe", "https://ci.pe falló: avisar a ana@pe"),
        ):
            self.assertEqual(server._sin_clave(escrita), limpia)

    async def test_the_second_report_with_the_same_address_is_recorded(self) -> None:
        await server.report_progress(self.ctx, "ini", "t1", "avance", repo_url=CON_CLAVE)
        self.client.link_repo.assert_not_awaited()
        self.assertEqual(self.client.add_task_comment.await_args.kwargs["meta"]["repo_url"], URL)
        # Con otro vínculo detrás: sin reconocer el suyo, la decisión se ataría al último.
        self.client.list_repo_links.return_value.append({"id": "rl2", "url": "https://github.com/x/z"})
        await server.record_decision(self.ctx, "ini", "t1", "Elegí A", repo_url=CON_CLAVE)
        self.assertEqual(self.client.add_task_decision.await_args.kwargs["repo_link_id"], "rl1")

    async def test_it_never_leaves_this_machine(self) -> None:
        self.client.list_repo_links.return_value = []
        self.client.list_space_repos.return_value = []
        self.client.register_space_repo.return_value = []
        self.client.unlink_repo.return_value = []
        await server.link_repo(self.ctx, "ini", "t1", CON_CLAVE)
        await server.report_verification(self.ctx, "ini", "t1", "ok", url=CON_CLAVE)
        await server.add_task_entry(
            self.ctx, "ini", "t1", "x", meta={"repo_url": CON_CLAVE, "mas": [{"url": CON_CLAVE}]}
        )
        out = await server.add_space_repos(self.ctx, "a1", [CON_CLAVE])
        self.assertEqual(out["added"], [URL])
        self.client.list_repo_links.return_value = [{"id": "rl1", "url": URL}]
        await server.unlink_repo(self.ctx, "ini", "t1", CON_CLAVE)
        self.client.unlink_repo.assert_awaited_once()
        self.assertNotIn("clave-inventada", f"{self.client.mock_calls}{out}")

    async def test_an_old_one_is_not_shown_to_the_agent(self) -> None:
        """Un servidor sin FV-20 puede devolver direcciones guardadas con su clave."""
        viejo = [{"id": "r1", "url": CON_CLAVE}, {"id": "r2", "url": "https://ana:cl@ve@github.com/x/y"}]
        for nombre in ("list_repo_links", "list_space_repos", "unlink_repo", "unregister_space_repo"):
            getattr(self.client, nombre).return_value = viejo
        salidas = [
            await server.get_repo_links(self.ctx, "ini", "t1"),
            await server.link_repo(self.ctx, "ini", "t1", URL),
            await server.unlink_repo(self.ctx, "ini", "t1", URL),
            await server.list_space_repos(self.ctx, "a1"),
            await server.add_space_repos(self.ctx, "a1", [URL, "git@github.com:x/y.git"]),
            await server.remove_space_repo(self.ctx, "a1", "https://github.com/x/y"),
        ]
        self.assertNotIn("clave-inventada", str(salidas))
        self.assertNotIn("cl@ve", str(salidas))
        self.assertEqual(len(salidas[4]["already"]), 2)  # type: ignore[call-overload]
        self.client.link_repo.assert_not_awaited()
